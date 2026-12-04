<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus"
import { computed, nextTick, onMounted, onUnmounted, reactive, ref } from "vue"
import { api, productQty, useLiveRefresh } from "./api"
import InfoTip from "./components/InfoTip.vue"
import { today } from "./composables/useErp"

const HOUR_MS = 36e5, DAY_MS = 24 * HOUR_MS, LANE_W = 112
const loading = ref(false), saving = ref(false), drawerVisible = ref(false), createDrawerVisible = ref(false), drawerTab = ref("pending")
const draggedRunId = ref<number | null>(null), suppressRunClick = ref(false), rangeExpanding = ref(false)
const pointerDrag = ref<{ runId: number; pointerId: number; originClientX: number; originScrollLeft: number; sourceStartOffset: number; sourceLineSlot: number; moved: boolean } | null>(null)
const timelinePan = ref<{ pointerId: number; lastX: number; lastY: number; moved: boolean } | null>(null)
const dropPreview = ref<{ lineSlot: number; left: number; width: number; label: string; startAt: number } | null>(null)
const pointerVisual = ref<{ lineSlot: number; left: number; width: number } | null>(null)
const timelineScroll = ref<HTMLElement>()
const runs = ref<any[]>([]), products = ref<any[]>([]), lineCount = ref(1)
const workingWeekdays = ref<Set<number>>(new Set([1, 2, 3, 4, 5]))
const calendarExceptions = ref<Map<string, boolean>>(new Map())
const autoSnap = ref(true), pixelsPerDay = ref(112), pastExtensionDays = ref(30), futureExtensionDays = ref(90)
const manualForm = reactive({ product_id: undefined as number | undefined, planned_quantity: 1, line_slot: 1, planned_start_date: today(), notes: "" })

const activeRuns = computed(() => runs.value.filter(r => ["PLANNED", "RUNNING"].includes(r.status)))
const pendingRuns = computed(() => activeRuns.value.filter(r => r.status === "PLANNED" && !r.schedule_locked && r.source_type !== "REPLENISHMENT"))
const confirmedRuns = computed(() => activeRuns.value.filter(r => r.status === "PLANNED" && r.schedule_locked && r.source_type !== "REPLENISHMENT"))
const manualRuns = computed(() => activeRuns.value.filter(r => r.status === "PLANNED" && r.source_type === "REPLENISHMENT"))
const runningRuns = computed(() => activeRuns.value.filter(r => r.status === "RUNNING"))
const lines = computed(() => Array.from({ length: lineCount.value }, (_, i) => i + 1))
const selectedProduct = computed(() => products.value.find(r => r.id === manualForm.product_id))

const baseStart = computed(() => { const t = new Date(); t.setHours(0, 0, 0, 0); const s = activeRuns.value.map(r => +new Date(r.planned_start_at)); return new Date(Math.min(t.getTime(), ...(s.length ? s : [t.getTime()]))) })
const baseEnd = computed(() => { const min = +baseStart.value + 14 * DAY_MS; const e = activeRuns.value.map(r => +new Date(r.planned_end_at)); return new Date(Math.max(min, ...(e.length ? [Math.max(...e) + 2 * DAY_MS] : [min]))) })
const timelineStart = computed(() => new Date(+baseStart.value - pastExtensionDays.value * DAY_MS))
const timelineEnd = computed(() => new Date(+baseEnd.value + futureExtensionDays.value * DAY_MS))
const totalDays = computed(() => Math.ceil((+timelineEnd.value - +timelineStart.value) / DAY_MS))
const timelineWidth = computed(() => totalDays.value * pixelsPerDay.value)
const axisTicks = computed(() => Array.from({ length: totalDays.value + 1 }, (_, d) => ({ day: d, label: fmtDate(new Date(+timelineStart.value + d * DAY_MS)) })))
const nowOffset = computed(() => (Date.now() - +timelineStart.value) / DAY_MS * pixelsPerDay.value)
const pointerPreviewRun = computed(() => runs.value.find(r => r.id === pointerDrag.value?.runId))

const fmtDate = (v: string | Date) => { const d = v instanceof Date ? v : new Date(v); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}` }
const localDT = (d: Date) => `${fmtDate(d)}T${[d.getHours(), d.getMinutes(), d.getSeconds()].map(n => String(n).padStart(2, "0")).join(":")}`
const productHue = (id: number) => (Number(id || 0) * 47 + 198) % 360
const runsOnLine = (slot: number) => activeRuns.value.filter(r => Number(r.line_slot) === slot)
const durHours = (r: any) => Math.max((+new Date(r.planned_end_at) - +new Date(r.planned_start_at)) / HOUR_MS, 1 / 60)
const durMs = (r: any) => Math.max(+new Date(r.planned_end_at) - +new Date(r.planned_start_at), 60000)
const durLabel = (r: any) => { const h = durHours(r); return h < 24 ? `${Math.max(Math.round(h), 1)} 小时` : `${(h / 24).toFixed(h >= 240 ? 0 : 1)} 天` }
const blockStyle = (r: any) => ({ left: `${(+new Date(r.planned_start_at) - +timelineStart.value) / DAY_MS * pixelsPerDay.value}px`, width: `${Math.max(durHours(r) / 24 * pixelsPerDay.value, 18)}px`, "--block-hue": `${productHue(r.product_id)}` })
const shortageText = (r: any) => (r.material_shortages || []).map((x: any) => `${x.name}缺 ${productQty(x.shortage_quantity)} ${x.unit}`).join("；")

const runTabs = computed(() => [
  { name: "pending", label: `系统建议 ${pendingRuns.value.length}`, rows: pendingRuns.value, cls: "pending-card", empty: "当前没有系统建议排期" },
  { name: "confirmed", label: `已人工排定 ${confirmedRuns.value.length}`, rows: confirmedRuns.value, cls: "confirmed-card", empty: "暂无已人工排定批次" },
  { name: "manual", label: `自主计划 ${manualRuns.value.length}`, rows: manualRuns.value, cls: "manual-card", empty: "暂无主动补库存计划，可点击页面上方“新建生产计划”" },
  { name: "running", label: `生产中 ${runningRuns.value.length}`, rows: runningRuns.value, cls: "running-card", empty: "当前没有生产中批次" },
])

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    const [settings, productionRuns, productRows, exRows] = await Promise.all([
      api<any>("/api/system/production-settings"), api<any[]>("/api/production/runs"),
      api<any[]>("/api/products"), api<any[]>("/api/system/calendar/exceptions").catch(() => [])
    ])
    lineCount.value = Math.max(Number(settings.line_count || 1), 1)
    autoSnap.value = settings.schedule_auto_snap !== false
    const days = String(settings.working_weekdays || "1,2,3,4,5").split(",").map(t => Number(t.trim())).filter(n => Number.isInteger(n) && n >= 1 && n <= 7)
    workingWeekdays.value = new Set(days.length ? days : [1, 2, 3, 4, 5])
    calendarExceptions.value = new Map((exRows || []).map((r: any) => [String(r.exception_date), Boolean(r.is_working_day)]))
    runs.value = productionRuns; products.value = productRows.filter(r => r.active !== false)
  } catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}

function snappedDate(raw: Date, slot: number, run: any) {
  const dur = durMs(run), grid = +timelineStart.value + Math.floor((+raw - +timelineStart.value) / DAY_MS) * DAY_MS
  const others = runsOnLine(slot).filter(r => r.id !== run.id)
  const bad = (c: number) => others.some(r => c < +new Date(r.planned_end_at) && c + dur > +new Date(r.planned_start_at))
  const edges = [...new Set(others.flatMap(r => [+new Date(r.planned_start_at) - dur, +new Date(r.planned_end_at)]))]
    .filter(c => !bad(c)).sort((a, b) => Math.abs(a - +raw) - Math.abs(b - +raw))
  const nearest = edges[0], thresh = 28 / pixelsPerDay.value * DAY_MS
  if (nearest !== undefined && (Math.abs(nearest - +raw) <= thresh || bad(+raw))) return new Date(nearest)
  return new Date(!bad(grid) ? grid : (nearest ?? grid))
}

function dropStartForOffset(off: number, slot: number, run: any) {
  const ptr = +timelineStart.value + Math.min(Math.max(off, 0), timelineWidth.value) / pixelsPerDay.value * DAY_MS
  const req = autoSnap.value ? snappedDate(new Date(ptr), slot, run) : new Date(ptr)
  const nm = new Date(); nm.setSeconds(0, 0); nm.setMinutes(nm.getMinutes() + 1)
  return req < nm ? nm : req
}
const dropStartForEvent = (e: DragEvent, slot: number, run: any) => dropStartForOffset(e.clientX - (e.currentTarget as HTMLElement).getBoundingClientRect().left, slot, run)
const draggedRun = (e: DragEvent) => runs.value.find(r => r.id === Number(e.dataTransfer?.getData("text/plain") || draggedRunId.value))
const startDrag = (e: DragEvent, run: any) => { if (run.status === "PLANNED") { draggedRunId.value = run.id; dropPreview.value = null; e.dataTransfer?.setData("text/plain", String(run.id)); if (e.dataTransfer) e.dataTransfer.effectAllowed = "move" } }
const finishDrag = () => { draggedRunId.value = null; dropPreview.value = null; pointerVisual.value = null }
function previewDrop(e: DragEvent, slot: number) {
  e.preventDefault(); const run = draggedRun(e)
  if (!run || run.status !== "PLANNED") return
  const ps = dropStartForEvent(e, slot, run)
  dropPreview.value = { lineSlot: slot, left: (+ps - +timelineStart.value) / DAY_MS * pixelsPerDay.value, width: Math.max(durMs(run) / DAY_MS * pixelsPerDay.value, 18), label: `落点 ${fmtDate(ps)}`, startAt: +ps }
  if (e.dataTransfer) e.dataTransfer.dropEffect = "move"
}

const isWorkDay = (d: Date) => { const k = fmtDate(d); return calendarExceptions.value.has(k) ? Boolean(calendarExceptions.value.get(k)) : workingWeekdays.value.has(d.getDay() === 0 ? 7 : d.getDay()) }
function nonWorkingDates(run: any, ps: Date) {
  const rate = Math.max(Number(run.effective_daily_capacity || 1), 1e-6)
  const end = new Date(+ps + Math.max((Number(run.planned_quantity || 1) / rate) * DAY_MS, 60000) - 1000)
  const out: string[] = [], cur = new Date(ps.getFullYear(), ps.getMonth(), ps.getDate()), ed = new Date(end.getFullYear(), end.getMonth(), end.getDate())
  while (cur <= ed) { isWorkDay(cur) || out.push(fmtDate(cur)); cur.setDate(cur.getDate() + 1) }
  return out
}
async function returnToPending(run: any) {
  if (run.schedule_locked && run.source_type !== "REPLENISHMENT") await api(`/api/production/runs/${run.id}/schedule`, { method: "DELETE" })
  await load(true); ElMessage.info("已取消保存，该批次已回到待排产列表")
}
async function putSchedule(run: any, line_slot: number, ps: Date, allow: boolean) {
  const upd = await api<any>(`/api/production/runs/${run.id}/schedule`, {
    method: "PUT", body: JSON.stringify({ line_slot, planned_start_at: localDT(ps), check_non_working_days: !allow, allow_non_working_days: allow })
  })
  ElMessage.success(`${run.product_name} 已安排到生产位 ${line_slot}，开始日期 ${fmtDate(upd.planned_start_at)}`)
  if (!upd.materials_ready) ElMessage.warning(`排期已保存；开工前请补料：${shortageText(upd)}`)
  await load(true)
}
async function saveSchedule(run: any, slot: number, ps: Date) {
  let allow = false
  const localNW = nonWorkingDates(run, ps)
  if (localNW.length) {
    try { await ElMessageBox.confirm(`该排期占用节假日/周末时间（${localNW.slice(0, 5).join("、")}），是否保存？`, "节假日/周末排期提醒", { confirmButtonText: "确认保存", cancelButtonText: "不保存，回到待排产列表", type: "warning" }); allow = true }
    catch { try { await returnToPending(run) } catch (e: any) { ElMessage.error(e.message) } finally { finishDrag() }; return }
  }
  saving.value = true
  try { await putSchedule(run, slot, ps, allow) }
  catch (err: any) {
    if (err?.status === 409 && err?.detail?.code === "NON_WORKING_DAY_CONFLICT") {
      try { await ElMessageBox.confirm(err.detail.message || "该排期占用节假日/周末时间，是否保存？", "节假日/周末排期提醒", { confirmButtonText: "确认保存", cancelButtonText: "不保存，回到待排产列表", type: "warning" }); await putSchedule(run, slot, ps, true) }
      catch (ce: any) { if (ce === "cancel" || ce === "close") await returnToPending(run); else ElMessage.error(ce.message) }
    } else ElMessage.error(err.message)
  } finally { saving.value = false; finishDrag() }
}
async function dropRun(e: DragEvent, slot: number) {
  e.preventDefault(); const run = draggedRun(e)
  if (run && run.status === "PLANNED") await saveSchedule(run, slot, dropPreview.value?.lineSlot === slot ? new Date(dropPreview.value.startAt) : dropStartForEvent(e, slot, run))
}

async function ensureTimelineRange() {
  const sc = timelineScroll.value
  if (!sc || rangeExpanding.value) return
  const edge = Math.max(pixelsPerDay.value * 7, sc.clientWidth * 0.2)
  if (sc.scrollLeft < edge) { rangeExpanding.value = true; pastExtensionDays.value += 90; await nextTick(); sc.scrollLeft += 90 * pixelsPerDay.value; rangeExpanding.value = false }
  else if (sc.scrollWidth - sc.scrollLeft - sc.clientWidth < edge) { rangeExpanding.value = true; futureExtensionDays.value += 90; await nextTick(); rangeExpanding.value = false }
}

const rmPtr = () => { window.removeEventListener("pointermove", moveBlock); window.removeEventListener("pointerup", endBlock); window.removeEventListener("pointercancel", cancelBlock); document.body.classList.remove("timeline-pointer-dragging") }
const rmPan = () => { window.removeEventListener("pointermove", movePan); window.removeEventListener("pointerup", endPan); window.removeEventListener("pointercancel", endPan); document.body.classList.remove("timeline-pan-active") }
function startTimelinePan(e: PointerEvent) {
  if (e.button !== 2 || pointerDrag.value) return
  e.preventDefault(); timelinePan.value = { pointerId: e.pointerId, lastX: e.clientX, lastY: e.clientY, moved: false }
  document.body.classList.add("timeline-pan-active")
  window.addEventListener("pointermove", movePan, { passive: false }); window.addEventListener("pointerup", endPan); window.addEventListener("pointercancel", endPan)
}
function movePan(e: PointerEvent) {
  const s = timelinePan.value, sc = timelineScroll.value
  if (!s || !sc || e.pointerId !== s.pointerId) return
  e.preventDefault(); const dx = e.clientX - s.lastX, dy = e.clientY - s.lastY
  if (Math.abs(dx) + Math.abs(dy) > 2) s.moved = true
  sc.scrollLeft -= dx; sc.scrollTop -= dy; s.lastX = e.clientX; s.lastY = e.clientY; void ensureTimelineRange()
}
async function endPan(e: PointerEvent) { if (timelinePan.value?.pointerId === e.pointerId) { e.preventDefault(); rmPan(); timelinePan.value = null; await ensureTimelineRange() } }

function startTimelineBlock(e: PointerEvent, run: any) {
  if (run.status !== "PLANNED" || e.button !== 0 || saving.value) return
  e.preventDefault()
  pointerDrag.value = { runId: run.id, pointerId: e.pointerId, originClientX: e.clientX, originScrollLeft: timelineScroll.value?.scrollLeft || 0, sourceStartOffset: (+new Date(run.planned_start_at) - +timelineStart.value) / DAY_MS * pixelsPerDay.value, sourceLineSlot: Number(run.line_slot), moved: false }
  draggedRunId.value = run.id; dropPreview.value = null; pointerVisual.value = null
  document.body.classList.add("timeline-pointer-dragging")
  window.addEventListener("pointermove", moveBlock, { passive: false }); window.addEventListener("pointerup", endBlock); window.addEventListener("pointercancel", cancelBlock)
}
function moveBlock(e: PointerEvent) {
  const s = pointerDrag.value; if (!s || e.pointerId !== s.pointerId) return
  const run = runs.value.find(r => r.id === s.runId); if (!run) return cancelBlock()
  const dx = e.clientX - s.originClientX; if (!s.moved && Math.abs(dx) < 4) return
  e.preventDefault(); s.moved = true
  const sc = timelineScroll.value
  if (sc) { const rect = sc.getBoundingClientRect(); if (e.clientX < rect.left + 44) sc.scrollLeft -= 18; if (e.clientX > rect.right - 44) sc.scrollLeft += 18 }
  const off = s.sourceStartOffset + dx + ((sc?.scrollLeft || 0) - s.originScrollLeft)
  const lane = document.elementsFromPoint(e.clientX, e.clientY).map(el => el.closest(".lane-track")).find(Boolean) as HTMLElement | undefined
  const slot = Number(lane?.dataset.lineSlot) > 0 ? Number(lane!.dataset.lineSlot) : (dropPreview.value?.lineSlot ?? s.sourceLineSlot)
  const w = Math.max(durMs(run) / DAY_MS * pixelsPerDay.value, 18)
  pointerVisual.value = { lineSlot: slot, left: Math.min(Math.max(off, 0), timelineWidth.value), width: w }
  const ps = dropStartForOffset(off, slot, run)
  dropPreview.value = { lineSlot: slot, left: (+ps - +timelineStart.value) / DAY_MS * pixelsPerDay.value, width: w, label: `开始 ${fmtDate(ps)}`, startAt: +ps }
}
async function endBlock(e: PointerEvent) {
  const s = pointerDrag.value; if (!s || e.pointerId !== s.pointerId) return
  const run = runs.value.find(r => r.id === s.runId), prev = dropPreview.value ? { ...dropPreview.value } : null
  rmPtr(); pointerDrag.value = null
  if (!s.moved || !run || !prev) return finishDrag()
  e.preventDefault(); suppressRunClick.value = true; await saveSchedule(run, prev.lineSlot, new Date(prev.startAt))
  window.setTimeout(() => { suppressRunClick.value = false }, 0)
}
const cancelBlock = () => { rmPtr(); pointerDrag.value = null; finishDrag() }
const openRuns = (tab = "pending") => { drawerTab.value = tab; drawerVisible.value = true }
const openTimelineRun = (run: any) => !suppressRunClick.value && openRuns(run.status === "RUNNING" ? "running" : run.source_type === "REPLENISHMENT" ? "manual" : run.schedule_locked ? "confirmed" : "pending")
const zoom = (d: number) => { pixelsPerDay.value = Math.min(Math.max(pixelsPerDay.value + d, 72), 200) }
async function scrollToNow() { await nextTick(); if (timelineScroll.value) timelineScroll.value.scrollLeft = Math.max(nowOffset.value - timelineScroll.value.clientWidth / 3 + LANE_W, 0) }
const disablePastDate = (v: Date) => { const c = new Date(); c.setHours(0, 0, 0, 0); return +v < +c }
const openCreatePlan = () => { Object.assign(manualForm, { product_id: undefined, planned_quantity: 1, line_slot: 1, planned_start_date: today(), notes: "" }); createDrawerVisible.value = true }

async function unlockSchedule(run: any) {
  try { await ElMessageBox.confirm(`恢复“${run.product_name}”为系统自动建议排期吗？`, "恢复自动排期", { type: "warning" }); await api(`/api/production/runs/${run.id}/schedule`, { method: "DELETE" }); ElMessage.success("已恢复自动建议排期"); await load(true) }
  catch (e: any) { if (e !== "cancel") ElMessage.error(e.message) }
}
async function createManualPlan() {
  if (!manualForm.product_id) return ElMessage.warning("请选择产品")
  if (!Number.isInteger(Number(manualForm.planned_quantity)) || Number(manualForm.planned_quantity) <= 0) return ElMessage.warning("计划数量必须是正整数")
  if (!Number(selectedProduct.value?.daily_capacity || 0)) return ElMessage.warning("该产品未设置单机日产能，请先在产品目录中配置")
  if (!selectedProduct.value?.bom_components?.length) return ElMessage.warning("该产品未配置 BOM，不能创建生产计划")
  saving.value = true
  try { await api("/api/production/runs/manual", { method: "POST", body: JSON.stringify(manualForm) }); ElMessage.success("自主生产计划已加入排产图"); createDrawerVisible.value = false; await load(true); openRuns("manual") }
  catch (e: any) { ElMessage.error(e.message) } finally { saving.value = false }
}
async function cancelManualRun(run: any) {
  try { await ElMessageBox.confirm(`确认取消自主计划“${run.run_no}”吗？`, "取消生产计划", { type: "warning" }); await api(`/api/production/runs/${run.id}/status`, { method: "PUT", body: JSON.stringify({ status: "CANCELLED" }) }); ElMessage.success("自主生产计划已取消"); await load(true) }
  catch (e: any) { if (e !== "cancel") ElMessage.error(e.message) }
}

onMounted(async () => { await load(); await scrollToNow() })
onUnmounted(() => { rmPtr(); rmPan() })
useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page scheduling-page">
    <div class="page-toolbar">
      <div />
      <div class="toolbar-right">
        <el-button-group>
          <el-button :disabled="pixelsPerDay <= 72" @click="zoom(-16)">缩小</el-button>
          <el-button @click="scrollToNow">现在</el-button>
          <el-button :disabled="pixelsPerDay >= 200" @click="zoom(16)">放大</el-button>
        </el-button-group>
        <el-button @click="openCreatePlan">新建生产计划</el-button>
        <el-button type="primary" @click="openRuns()"><el-badge :value="pendingRuns.length" :hidden="!pendingRuns.length"><span>待排产</span></el-badge></el-button>
      </div>
    </div>

    <div class="content-card schedule-card" v-loading="loading || saving">
      <div class="card-head">
        <h3>订单排产<InfoTip content="任务块长度由生产数量和单机日产量计算。左键拖动任务块调整排期；在时间轴内按住右键可上下、左右平移，日期范围会自动扩展。" /></h3>
        <span>{{ lineCount }} 个生产位 · {{ pendingRuns.length }} 个系统建议 · {{ manualRuns.length }} 个自主计划 · {{ runningRuns.length }} 个生产中</span>
      </div>
      <div ref="timelineScroll" class="timeline-scroll" :class="{ 'is-panning': Boolean(timelinePan) }" @pointerdown="startTimelinePan" @contextmenu.prevent @scroll="ensureTimelineRange">
        <div class="timeline-grid" :style="{ width: `${timelineWidth + LANE_W}px` }">
          <div class="axis-row">
            <div class="lane-label axis-label">日期</div>
            <div class="axis-track" :style="{ width: `${timelineWidth}px` }"><div v-for="t in axisTicks" :key="t.day" class="axis-tick" :style="{ left: `${t.day * pixelsPerDay}px` }"><span>{{ t.label }}</span></div></div>
          </div>
          <div v-for="slot in lines" :key="slot" class="lane-row">
            <div class="lane-label"><strong>{{ slot }} 号机</strong><span>{{ runsOnLine(slot).length }} 个批次</span></div>
            <div class="lane-track" :data-line-slot="slot" :style="{ width: `${timelineWidth}px`, '--day-width': `${pixelsPerDay}px` }" @dragover="previewDrop($event, slot)" @drop="dropRun($event, slot)">
              <div v-if="nowOffset >= 0 && nowOffset <= timelineWidth" class="now-line" :style="{ left: `${nowOffset}px` }" />
              <div v-if="dropPreview?.lineSlot === slot" class="drop-preview" :style="{ left: `${dropPreview.left}px`, width: `${dropPreview.width}px` }"><span>{{ dropPreview.label }}</span></div>
              <div v-if="pointerVisual?.lineSlot === slot && pointerPreviewRun" class="schedule-block pointer-visual" :style="{ left: `${pointerVisual.left}px`, width: `${pointerVisual.width}px`, '--block-hue': `${productHue(pointerPreviewRun.product_id)}` }">
                <strong>{{ pointerPreviewRun.product_name }}</strong><span>{{ productQty(pointerPreviewRun.planned_quantity) }} {{ pointerPreviewRun.unit }} · {{ durLabel(pointerPreviewRun) }}</span>
              </div>
              <div v-for="run in runsOnLine(slot)" :key="run.id" class="schedule-block" :class="{ suggested: run.status === 'PLANNED' && !run.schedule_locked, confirmed: run.status === 'PLANNED' && run.schedule_locked, manual: run.source_type === 'REPLENISHMENT', running: run.status === 'RUNNING', 'is-pointer-dragging': pointerDrag?.runId === run.id && pointerDrag?.moved }" :style="blockStyle(run)" @pointerdown="startTimelineBlock($event, run)" @click="openTimelineRun(run)">
                <strong>{{ run.product_name }}</strong>
                <span>{{ productQty(run.planned_quantity) }} {{ run.unit }} · {{ durLabel(run) }}</span>
                <em v-if="run.status === 'RUNNING'">生产中</em><em v-else-if="!run.materials_ready" class="shortage-mark">缺料</em><em v-else-if="run.source_type === 'REPLENISHMENT'">自主计划</em><em v-else-if="run.schedule_locked">人工调整</em><em v-else>建议</em>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div class="timeline-legend">
        <span><i class="legend-dot suggested-dot" />系统建议：来自未满足客单</span><span><i class="legend-dot manual-dot" />自主计划：用于主动补库存</span>
        <span><i class="legend-dot confirmed-dot" />已人工排定，可继续拖动</span><span><i class="legend-dot running-dot" />正在生产，不可拖动</span>
      </div>
    </div>

    <el-drawer v-model="drawerVisible" title="排产批次" size="min(520px, 94vw)" :modal="false">
      <el-tabs v-model="drawerTab">
        <el-tab-pane v-for="tab in runTabs" :key="tab.name" :label="tab.label" :name="tab.name">
          <el-empty v-if="!tab.rows.length" :description="tab.empty" />
          <div v-else class="run-list">
            <article v-for="run in tab.rows" :key="run.id" class="run-card" :class="tab.cls" :style="{ '--block-hue': `${productHue(run.product_id)}` }" :draggable="tab.name !== 'running'" @dragstart="tab.name !== 'running' && startDrag($event, run)" @dragend="finishDrag">
              <div class="run-card-head">
                <strong>{{ run.product_name }}</strong>
                <el-tag v-if="tab.name === 'running'" type="warning" size="small">生产中</el-tag>
                <div v-else>
                  <el-button link type="primary" @click="$router.push('/lite-production/completion')">登记完工</el-button>
                  <el-button v-if="tab.name === 'confirmed'" link @click="unlockSchedule(run)">恢复自动</el-button>
                  <el-button v-if="tab.name === 'manual'" link type="danger" @click="cancelManualRun(run)">取消</el-button>
                </div>
              </div>
              <span>{{ run.product_sku }}<template v-if="tab.name !== 'running'"> · {{ run.run_no }}</template><template v-if="tab.name === 'manual'"> · 主动补库存</template><template v-if="tab.name === 'running'"> · 生产位 {{ run.line_slot }}</template></span>
              <div v-if="tab.name !== 'running'" class="run-metrics">
                <b>{{ productQty(run.planned_quantity) }} {{ run.unit }}</b>
                <span>{{ tab.name === 'confirmed' ? `生产位 ${run.line_slot}` : durLabel(run) }}</span>
                <span>{{ tab.name === 'confirmed' ? `模具位 ${run.mold_slot}` : tab.name === 'pending' ? `建议生产位 ${run.line_slot}` : `生产位 ${run.line_slot}` }}</span>
              </div>
              <small v-if="tab.name === 'running'">预计 {{ fmtDate(run.planned_end_at) }} 完成</small>
              <small v-else>{{ tab.name === 'pending' ? '建议 ' : '' }}{{ fmtDate(run.planned_start_at) }} 至 {{ fmtDate(run.planned_end_at) }}<template v-if="tab.name === 'manual' && run.notes"> · {{ run.notes }}</template></small>
              <el-alert v-if="tab.name !== 'running' && !run.materials_ready" :title="shortageText(run)" type="warning" :closable="false" show-icon />
            </article>
          </div>
        </el-tab-pane>
      </el-tabs>
    </el-drawer>

    <el-drawer v-model="createDrawerVisible" title="新建自主生产计划" size="min(520px, 94vw)">
      <el-alert title="用于主动补充成品库存；若存在同产品的客单缺口，系统会优先按交期分配本批次，剩余数量完工后进入自由库存。" type="info" :closable="false" show-icon />
      <el-form label-position="top" class="create-plan-form">
        <el-form-item label="产品" required>
          <el-select v-model="manualForm.product_id" filterable placeholder="按编码或名称选择产品" style="width:100%">
            <el-option v-for="p in products" :key="p.id" :label="`${p.sku} · ${p.name}`" :value="p.id">
              <div class="product-option"><span>{{ p.sku }} · {{ p.name }}</span><small>{{ p.daily_capacity > 0 ? `日产能 ${productQty(p.daily_capacity)} ${p.unit}` : '未配置日产能' }}</small></div>
            </el-option>
          </el-select>
        </el-form-item>
        <el-alert v-if="selectedProduct && !Number(selectedProduct.daily_capacity || 0)" title="该产品的单机日产能为 0，请先在产品目录编辑产品后再排产。" type="warning" :closable="false" show-icon />
        <div class="form-grid">
          <el-form-item label="计划数量" required><el-input-number v-model="manualForm.planned_quantity" :min="1" :precision="0" style="width:100%" /></el-form-item>
          <el-form-item label="生产位" required><el-select v-model="manualForm.line_slot" style="width:100%"><el-option v-for="l in lines" :key="l" :label="`${l} 号机`" :value="l" /></el-select></el-form-item>
        </div>
        <el-form-item label="计划开始日期" required><el-date-picker v-model="manualForm.planned_start_date" type="date" value-format="YYYY-MM-DD" :disabled-date="disablePastDate" style="width:100%" /></el-form-item>
        <el-form-item label="备注"><el-input v-model="manualForm.notes" type="textarea" :rows="3" /></el-form-item>
      </el-form>
      <div class="drawer-footer"><el-button @click="createDrawerVisible = false">取消</el-button><el-button type="primary" :loading="saving" @click="createManualPlan">创建并加入排产图</el-button></div>
    </el-drawer>
  </div>
</template>

<style scoped>
.schedule-card { overflow: hidden; }
.timeline-scroll { overflow: auto; max-height: calc(100vh - 300px); min-height: 310px; border-block: 1px solid var(--el-border-color-lighter); cursor: default; &.is-panning { cursor: grabbing; user-select: none; } }
.timeline-grid { position: relative; min-width: 100%; }
.axis-row, .lane-row { display: flex; }
.axis-row { position: sticky; top: 0; z-index: 8; height: 46px; background: var(--el-bg-color); border-bottom: 1px solid var(--el-border-color); }
.lane-row { height: 60px; border-bottom: 1px solid var(--el-border-color-lighter); }
.lane-label { position: sticky; left: 0; z-index: 6; box-sizing: border-box; display: flex; flex: 0 0 112px; flex-direction: column; justify-content: center; width: 112px; padding: 0 14px; background: var(--el-bg-color); border-right: 1px solid var(--el-border-color); strong { font-size: 14px; } span { margin-top: 4px; color: var(--el-text-color-secondary); font-size: 12px; } }
.axis-label { z-index: 10; color: var(--el-text-color-regular); font-weight: 600; }
.axis-track, .lane-track { position: relative; flex: 0 0 auto; }
.axis-tick { position: absolute; inset: 0 auto 0 0; border-left: 1px solid var(--el-border-color-lighter); span { position: absolute; top: 14px; left: 8px; width: 110px; color: var(--el-text-color-secondary); font-size: 12px; white-space: nowrap; } }
.lane-track { background-color: var(--el-fill-color-extra-light); background-image: repeating-linear-gradient(to right, transparent 0, transparent calc(var(--day-width) - 1px), var(--el-border-color) calc(var(--day-width) - 1px), var(--el-border-color) var(--day-width)); &:hover { background-color: var(--el-color-primary-light-9); } }
.now-line { position: absolute; inset: 0 auto 0 0; z-index: 4; width: 2px; background: var(--el-color-danger); pointer-events: none; }
.drop-preview { position: absolute; top: 5px; z-index: 7; box-sizing: border-box; height: 50px; background: color-mix(in srgb, var(--el-color-primary) 12%, transparent); border: 2px dashed var(--el-color-primary); border-radius: 7px; pointer-events: none; span { position: absolute; top: 50%; left: 8px; padding: 2px 6px; color: var(--el-color-primary-dark-2); background: rgb(255 255 255 / 88%); border-radius: 4px; font-size: 11px; white-space: nowrap; transform: translateY(-50%); } }
.schedule-block {
  position: absolute; top: 9px; z-index: 3; box-sizing: border-box; height: 42px; padding: 5px 8px; overflow: hidden;
  color: hsl(var(--block-hue), 42%, 24%); background: hsl(var(--block-hue), 72%, 87%); border: 1px solid hsl(var(--block-hue), 60%, 62%);
  border-radius: 7px; box-shadow: 0 2px 5px rgb(0 0 0 / 8%); cursor: grab; touch-action: none; user-select: none;
  &:active { cursor: grabbing; } &.is-pointer-dragging { opacity: 0.2; }
  &.pointer-visual { z-index: 6; cursor: grabbing; opacity: 0.88; pointer-events: none; box-shadow: 0 6px 16px rgb(0 0 0 / 18%); }
  strong, span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  strong { font-size: 13px; } span { margin-top: 1px; font-size: 11px; opacity: 0.82; }
  em { position: absolute; top: 5px; right: 6px; padding: 1px 4px; background: rgb(255 255 255 / 72%); border-radius: 3px; font-size: 10px; font-style: normal; &.shortage-mark { color: var(--el-color-danger); background: var(--el-color-danger-light-9); } }
  &.suggested { background: hsl(var(--block-hue), 65%, 94%); border-style: dashed; }
  &.manual { background: var(--el-color-success-light-8); border-color: var(--el-color-success); }
  &.running, &.running.manual { color: #633c04; background: var(--el-color-warning-light-7); border-color: var(--el-color-warning); cursor: default; }
}
.timeline-legend { display: flex; flex-wrap: wrap; gap: 22px; padding: 14px 20px; color: var(--el-text-color-secondary); font-size: 12px; span { display: inline-flex; align-items: center; gap: 7px; } }
.legend-dot { width: 10px; height: 10px; border-radius: 3px; }
.suggested-dot { background: var(--el-color-primary-light-8); border: 1px dashed var(--el-color-primary); }
.confirmed-dot { background: var(--el-color-primary-light-5); }
.manual-dot { background: var(--el-color-success-light-5); }
.running-dot { background: var(--el-color-warning-light-5); }
.run-list { display: grid; gap: 12px; }
.run-card { --block-hue: 210; display: grid; gap: 8px; padding: 15px 16px; background: var(--el-fill-color-extra-light); border: 1px solid var(--el-border-color-lighter); border-left: 4px solid hsl(var(--block-hue), 58%, 55%); border-radius: 8px; > span, small { color: var(--el-text-color-secondary); font-size: 12px; } }
.pending-card, .confirmed-card, .manual-card { cursor: grab; }
.running-card { border-left-color: var(--el-color-warning); }
.manual-card { border-left-color: var(--el-color-success); }
.run-card-head, .run-metrics { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.run-metrics { justify-content: flex-start; b { margin-right: auto; } span { color: var(--el-text-color-secondary); font-size: 12px; } }
.create-plan-form { margin-top: 20px; }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
.product-option { display: flex; align-items: center; justify-content: space-between; gap: 18px; small { color: var(--el-text-color-secondary); } }
@media (max-width: 900px) { .page-toolbar .el-alert { min-width: 100%; } .timeline-scroll { max-height: none; } .form-grid { grid-template-columns: 1fr; gap: 0; } }
</style>
