<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, nextTick, onMounted, reactive, ref, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import { api, money, qty, useLiveRefresh } from "./api"
import DraftUndoBar, { type DraftRecord } from "./components/DraftUndoBar.vue"
import PrintBrandHeader from "./components/PrintBrandHeader.vue"
import QuantityInput from "./components/QuantityInput.vue"
import { today } from "./composables/useErp"
import { printWithSavedSize } from "./print"

type Direction = "INBOUND" | "OUTBOUND"
interface DocumentLine { item_id?: number; order_item_id?: number; quantity: number; unit_price: number }

const props = withDefaults(defineProps<{ embedded?: boolean; initialDirection?: Direction; initialOrderId?: number; initialDraft?: DraftRecord | null }>(), { embedded: false, initialDirection: "INBOUND", initialOrderId: 0, initialDraft: null })
const emit = defineEmits<{ saved: [payload: { direction: Direction; scope: string; keyword: string }]; view: [payload: { direction: Direction; scope: string; keyword: string }]; draftSaved: [] }>()

const route = useRoute(), router = useRouter()
const saving = ref(false), savingDraft = ref(false), loading = ref(false), successDialog = ref(false)
const savedDirection = ref<Direction | null>(null), savedDocumentNo = ref(""), currentDraftId = ref<number | null>(null)
const draftBarRef = ref<InstanceType<typeof DraftUndoBar> | null>(null)
const inventory = ref<any[]>([]), linkedOrder = ref<any>(null), documentNo = ref("提交后自动生成"), direction = ref<Direction>(props.initialDirection)
const form = reactive({ counterparty_name: "", counterparty_phone: "", counterparty_address: "", occurred_date: today(), operator: "", notes: "", items: [] as DocumentLine[] })

const orderId = computed(() => Number.isInteger(props.initialOrderId) && props.initialOrderId > 0 ? props.initialOrderId : (Number.isInteger(Number(route.query.order_id)) && Number(route.query.order_id) > 0 ? Number(route.query.order_id) : 0))
const title = computed(() => direction.value === "INBOUND" ? "入库单" : "出库单")
const successTitle = computed(() => savedDirection.value === "INBOUND" ? "入库成功" : "出库成功")
const savedDocumentTitle = computed(() => savedDirection.value === "INBOUND" ? "入库单" : "出库单")
const counterpartyLabel = computed(() => direction.value === "INBOUND" ? "供应商" : "收货单位")
const availableItems = computed(() => !linkedOrder.value ? inventory.value : inventory.value.filter(i => new Set(linkedOrder.value.items.map((l: any) => Number(l.product_id))).has(Number(i.id))))

const itemOf = (l: any) => inventory.value.find(i => Number(i.id) === Number(l.item_id))
const itemLabel = (i: any) => [i.sku, i.name, i.spec].filter(Boolean).join(" · ")
const chineseDate = (v: string) => { if (!v) return "-"; const [y, m, d] = v.split("-"); return `${y} 年 ${Number(m)} 月 ${Number(d)} 日` }
const ensureMinLines = (min = 5) => { while (form.items.length < min) form.items.push({ quantity: 1, unit_price: 0 }) }
const clearLine = (l: any) => Object.assign(l, { item_id: undefined, order_item_id: undefined, quantity: 1, unit_price: 0 })
const clearAll = () => { form.items.splice(0, form.items.length, { quantity: 1, unit_price: 0 }); ensureMinLines(); documentNo.value = "提交后自动生成" }
function itemChanged(l: any) {
  const item = itemOf(l); if (!item) return
  const ol = linkedOrder.value?.items.find((c: any) => Number(c.product_id) === Number(l.item_id))
  l.order_item_id = ol?.id
  l.unit_price = Number(ol?.unit_price ?? (direction.value === "INBOUND" ? item.cost_price : item.sale_price) ?? 0)
  if (ol) l.quantity = Math.min(Number(ol.remaining_quantity || 0), Number(ol.reserved_quantity || 0))
  documentNo.value = "提交后自动生成"
}
function replacementQty(l: any) {
  const ol = linkedOrder.value && l.order_item_id ? linkedOrder.value.items.find((c: any) => Number(c.id) === Number(l.order_item_id)) : null
  return ol ? Math.max(0, Number(l.quantity || 0) - Math.max(Number(ol.quantity || 0) - Number(ol.shipped_quantity || 0), 0)) : 0
}
const originalQty = (l: any) => Math.max(0, Number(l.quantity || 0) - replacementQty(l))
const totalAmount = computed(() => form.items.reduce((s, l) => s + originalQty(l) * Number(l.unit_price || 0), 0))
const savedPayload = () => ({ direction: direction.value, scope: itemOf(form.items.find(l => l.item_id) || {})?.kind || "PART", keyword: documentNo.value })

function applyOrder(order: any) {
  linkedOrder.value = order; direction.value = "OUTBOUND"
  Object.assign(form, { counterparty_name: order.customer_name || "", counterparty_phone: order.customer_phone || "", counterparty_address: order.customer_address || "", notes: `客户订单 ${order.order_no} 出库` })
  form.items = order.items.filter((l: any) => Number(l.remaining_quantity) > 0).map((l: any) => ({ item_id: Number(l.product_id), order_item_id: Number(l.id), quantity: Math.min(Number(l.remaining_quantity || 0), Number(l.reserved_quantity || 0)), unit_price: Number(l.unit_price || 0) })).filter((l: DocumentLine) => l.quantity > 0)
  if (!form.items.length) { ElMessage.warning("该订单当前没有已预留可出库的库存，请先确认备货后再出库"); form.items.push({ quantity: 1, unit_price: 0 }) }
}
async function applyDraft(draft: DraftRecord) {
  documentNo.value = "提交后自动生成"; currentDraftId.value = draft.id
  const p = draft.payload || {}
  if (draft.entry_type === "ORDER_SHIP") {
    const oid = Number(p.order_id || 0)
    linkedOrder.value = oid > 0 ? await api(`/api/orders/${oid}`).catch((e: any) => { ElMessage.error(e.message); return null }) : null
    direction.value = "OUTBOUND"
    Object.assign(form, { counterparty_name: p.counterparty_name || linkedOrder.value?.customer_name || "", counterparty_phone: p.counterparty_phone || linkedOrder.value?.customer_phone || "", counterparty_address: p.counterparty_address || linkedOrder.value?.customer_address || "", occurred_date: p.occurred_date || today(), operator: p.operator || "", notes: p.notes || "" })
    if (Array.isArray(p.items) && p.items.length) {
      form.items = p.items.map((l: any) => { const ol = linkedOrder.value?.items?.find((c: any) => Number(c.id) === Number(l.order_item_id)); return { item_id: ol ? Number(ol.product_id) : (l.item_id ? Number(l.item_id) : undefined), order_item_id: l.order_item_id ? Number(l.order_item_id) : undefined, quantity: Number(l.quantity || 1), unit_price: Number(l.unit_price ?? ol?.unit_price ?? 0) } })
    } else if (p.ship_all && linkedOrder.value) { applyOrder(linkedOrder.value); currentDraftId.value = draft.id }
    else form.items = [{ quantity: 1, unit_price: 0 }]
  } else {
    linkedOrder.value = null; direction.value = p.direction === "OUTBOUND" ? "OUTBOUND" : "INBOUND"
    Object.assign(form, { counterparty_name: p.counterparty_name || "", counterparty_phone: p.counterparty_phone || "", counterparty_address: p.counterparty_address || "", occurred_date: p.occurred_date || today(), operator: p.operator || "", notes: p.notes || "" })
    form.items = (Array.isArray(p.items) ? p.items : []).map((l: any) => ({ item_id: l.item_id ? Number(l.item_id) : undefined, quantity: Number(l.quantity || 1), unit_price: Number(l.unit_price || 0) }))
    if (!form.items.length) form.items.push({ quantity: 1, unit_price: 0 })
  }
  ensureMinLines()
}
async function loadInventory(silent = false) {
  if (!silent) loading.value = true
  try { inventory.value = await api("/api/inventory") } catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
async function initialise() {
  await loadInventory()
  if (props.initialDraft) await applyDraft(props.initialDraft)
  else if (!props.embedded && route.query.draft_id) {
    const did = Number(route.query.draft_id)
    if (Number.isInteger(did) && did > 0) {
      try { const found = (await api<DraftRecord[]>("/api/drafts?entry_type=STOCK_DOCUMENT,ORDER_SHIP&include_submitted=false")).find(i => i.id === did); found ? await applyDraft(found) : (ElMessage.warning(`未找到草稿 #${did}`), form.items.push({ quantity: 1, unit_price: 0 })) }
      catch (e: any) { ElMessage.error(e.message); form.items.push({ quantity: 1, unit_price: 0 }) }
    }
  } else if (orderId.value) { try { applyOrder(await api(`/api/orders/${orderId.value}`)) } catch (e: any) { ElMessage.error(e.message) } }
  else if (!form.items.length) form.items.push({ quantity: 1, unit_price: 0 })
  ensureMinLines()
}
function validateLines() {
  const lines = form.items.filter(l => l.item_id)
  if (!lines.length) return ElMessage.warning("请至少填写一项物料"), null
  if (lines.some(l => Number(l.quantity) <= 0)) return ElMessage.warning("物料数量必须大于 0"), null
  const ids = lines.map(l => Number(l.item_id))
  if (new Set(ids).size !== ids.length) return ElMessage.warning("同一张单据不能重复添加相同物料"), null
  if (lines.some(l => itemOf(l)?.kind === "PRODUCT" && !Number.isInteger(Number(l.quantity)))) return ElMessage.warning("产品数量必须是整数"), null
  return lines
}
const buildDraftTitle = (lines: DocumentLine[]) => linkedOrder.value ? `订单出库 ${linkedOrder.value.order_no}${form.counterparty_name ? ` · ${form.counterparty_name}` : ""}` : `${direction.value === "INBOUND" ? "入库单" : "出库单"}${form.counterparty_name ? ` · ${form.counterparty_name}` : ""}（${lines.length} 项）`
function buildSubmitPayload(lines: DocumentLine[]) {
  const meta = { counterparty_name: form.counterparty_name, counterparty_phone: form.counterparty_phone, counterparty_address: form.counterparty_address, occurred_date: form.occurred_date, operator: form.operator, notes: form.notes }
  if (linkedOrder.value) return { order_id: linkedOrder.value.id, items: lines.map(l => ({ order_item_id: l.order_item_id, quantity: Number(l.quantity), unit_price: Number(l.unit_price || 0) })), ...meta }
  return { direction: direction.value, ...meta, items: lines.map(l => ({ item_id: l.item_id, quantity: Number(l.quantity), unit_price: Number(l.unit_price || 0) })) }
}
async function saveDraft() {
  const lines = validateLines(); if (!lines) return
  savingDraft.value = true
  try {
    const entry_type = linkedOrder.value || orderId.value ? "ORDER_SHIP" : "STOCK_DOCUMENT", titleText = buildDraftTitle(lines), payload = buildSubmitPayload(lines)
    if (currentDraftId.value) await api(`/api/drafts/${currentDraftId.value}`, { method: "PUT", body: JSON.stringify({ title: titleText, payload }) })
    else currentDraftId.value = (await api<DraftRecord>("/api/drafts", { method: "POST", body: JSON.stringify({ entry_type, title: titleText, payload }) })).id
    ElMessage.success("草稿已保存"); draftBarRef.value?.reload(); emit("draftSaved")
  } catch (e: any) { ElMessage.error(e.message) } finally { savingDraft.value = false }
}
async function submit() {
  const lines = validateLines(); if (!lines) return
  saving.value = true
  try {
    let result: any
    if (currentDraftId.value) {
      await api(`/api/drafts/${currentDraftId.value}`, { method: "PUT", body: JSON.stringify({ title: buildDraftTitle(lines), payload: buildSubmitPayload(lines) }) })
      result = (await api<{ result: any }>(`/api/drafts/${currentDraftId.value}/submit`, { method: "POST" })).result
      currentDraftId.value = null
    } else if (linkedOrder.value) {
      const p = buildSubmitPayload(lines) as any; delete p.order_id
      result = await api(`/api/orders/${linkedOrder.value.id}/ship`, { method: "POST", body: JSON.stringify(p) })
    } else {
      result = await api("/api/stock/documents", { method: "POST", body: JSON.stringify(buildSubmitPayload(lines)) })
    }
    documentNo.value = savedDocumentNo.value = result.transaction_no; savedDirection.value = direction.value; successDialog.value = true
    await loadInventory(true); draftBarRef.value?.reload(); emit("saved", savedPayload())
  } catch (e: any) { ElMessage.error(e.message) } finally { saving.value = false }
}
function viewDocument() {
  if (documentNo.value === "提交后自动生成") return
  const payload = savedPayload()
  if (props.embedded) return emit("view", payload)
  router.push({ path: linkedOrder.value ? "/lite-orders/documents" : "/lite-stock-documents/list", query: { keyword: payload.keyword, scope: payload.scope, ...(!linkedOrder.value && { direction: direction.value === "INBOUND" ? "inbound" : "outbound" }) } })
}
const printSavedDocument = async () => { successDialog.value = false; await nextTick(); await printWithSavedSize() }

watch(direction, () => { if (linkedOrder.value) direction.value = "OUTBOUND"; documentNo.value = "提交后自动生成" })
onMounted(initialise); useLiveRefresh(() => loadInventory(true))
</script>

<template>
  <div :class="['stock-document-page', { 'erp-page': !embedded, embedded }]" v-loading="loading">
    <DraftUndoBar v-if="!embedded" ref="draftBarRef" class="no-print" :entry-types="['STOCK_DOCUMENT', 'ORDER_SHIP']" @edit-draft="applyDraft" @undone="loadInventory(true)" @submitted="loadInventory(true)" />
    <section class="content-card document-card">
      <header v-if="!embedded || linkedOrder" class="card-head document-card-head">
        <div><h3 v-if="!embedded">出入库开单</h3><p v-if="linkedOrder" class="order-hint">由客户订单 {{ linkedOrder.order_no }} 回填，提交后同步更新订单状态</p></div>
        <el-segmented v-if="!embedded" v-model="direction" :options="[{ label: '入库', value: 'INBOUND' }, { label: '出库', value: 'OUTBOUND' }]" :disabled="Boolean(linkedOrder)" class="direction-switch no-print" />
      </header>
      <div class="document-sheet">
        <div class="document-head"><PrintBrandHeader class="head-brand" /><h1>{{ title }}</h1><div class="document-number"><span class="no-label">NO.</span><strong>{{ documentNo }}</strong></div></div>
        <div class="document-meta">
          <label><span>{{ counterpartyLabel }}</span><el-input v-model="form.counterparty_name" class="no-print" :placeholder="`请输入${counterpartyLabel}`" /><strong class="print-only">{{ form.counterparty_name || '-' }}</strong></label>
          <label><span>联系电话</span><el-input v-model="form.counterparty_phone" class="no-print" placeholder="选填" /><strong class="print-only">{{ form.counterparty_phone || '-' }}</strong></label>
          <label><span>日期</span><el-date-picker v-model="form.occurred_date" type="date" value-format="YYYY-MM-DD" format="YYYY-MM-DD" class="no-print" style="width:100%" /><strong class="print-only">{{ chineseDate(form.occurred_date) }}</strong></label>
          <label class="address-field"><span>{{ direction === 'INBOUND' ? '供应商地址' : '收货地址' }}</span><el-input v-model="form.counterparty_address" class="no-print" placeholder="选填" /><strong class="print-only">{{ form.counterparty_address || '-' }}</strong></label>
        </div>
        <div class="line-actions no-print"><span>物料明细</span><div><el-button @click="form.items.push({ quantity: 1, unit_price: 0 })">添加一行</el-button><el-button type="danger" plain @click="clearAll">全部清空</el-button></div></div>
        <table class="doc-table document-lines">
          <colgroup><col class="col-idx"><col><col class="col-qty"><col class="col-unit"><col class="col-price"><col class="col-sub"><col class="col-remark"></colgroup>
          <thead><tr><th class="ta-c">序号</th><th class="ta-c">物料及规格型号</th><th class="ta-c">数量</th><th class="ta-c">单位</th><th class="ta-c">单价</th><th class="ta-c">小计</th><th class="ta-c">备注</th><th class="ta-c no-print">操作</th></tr></thead>
          <tbody>
            <tr v-for="(row, index) in form.items" :key="index">
              <td class="ta-c">{{ index + 1 }}</td>
              <td><el-select v-model="row.item_id" class="no-print" filterable placeholder="搜索编码或名称" style="width:100%" @change="itemChanged(row)"><el-option v-for="i in availableItems" :key="i.id" :label="`${i.sku} · ${i.name}`" :value="i.id" /></el-select><span class="print-only ta-c">{{ itemOf(row) ? itemLabel(itemOf(row)) : '' }}</span></td>
              <td class="ta-r"><QuantityInput v-model="row.quantity" class="no-print" :integer="itemOf(row)?.kind === 'PRODUCT'" :min="0" /><span class="print-only">{{ qty(row.quantity) }}</span></td>
              <td class="ta-c">{{ itemOf(row)?.unit || '' }}</td>
              <td class="ta-r"><el-input-number v-model="row.unit_price" class="no-print" :min="0" :precision="2" :controls="false" /><span class="print-only">{{ money(row.unit_price) }}</span></td>
              <td class="ta-r">{{ money(originalQty(row) * Number(row.unit_price || 0)) }}</td>
              <td class="ta-l"><span v-if="replacementQty(row) > 0">换货 {{ replacementQty(row) }}</span></td>
              <td class="ta-c no-print"><el-button link type="danger" @click="clearLine(row)">清空</el-button></td>
            </tr>
          </tbody>
          <tfoot><tr><td colspan="2" class="ta-l">合计金额（人民币）　{{ money(totalAmount) }}</td><td colspan="5" class="ta-l">备注：{{ form.notes || '-' }}</td><td class="no-print" /></tr></tfoot>
        </table>
        <div class="document-footer-fields">
          <label><span>经办人</span><el-input v-model="form.operator" class="no-print" placeholder="选填，打印后显示在制单处" /><strong class="print-only">{{ form.operator || '-' }}</strong></label>
          <label><span>备注</span><el-input v-model="form.notes" class="no-print" placeholder="填写本单说明，打印后显示在合计行" /><strong class="print-only">{{ form.notes || '-' }}</strong></label>
        </div>
        <div class="signature-row"><span>制单：{{ form.operator || '________________' }}</span><span>仓库：________________</span><span>审核：________________</span></div>
      </div>
      <footer class="document-actions no-print">
        <el-button v-if="documentNo !== '提交后自动生成'" @click="viewDocument">查看已保存单据</el-button>
        <el-button v-if="documentNo !== '提交后自动生成'" @click="printWithSavedSize()">打印{{ title }}</el-button>
        <el-button v-if="documentNo === '提交后自动生成'" :loading="savingDraft" @click="saveDraft">存为草稿</el-button>
        <el-button v-if="documentNo === '提交后自动生成'" type="primary" :loading="saving" @click="submit">保存并{{ direction === 'INBOUND' ? '入库' : '出库' }}</el-button>
      </footer>
    </section>
    <el-dialog v-model="successDialog" append-to-body width="min(420px, 92vw)" class="stock-document-success-dialog no-print" :close-on-click-modal="false">
      <div class="document-success-content"><div class="document-success-mark" aria-hidden="true">✓</div><h2>{{ successTitle }}</h2><p>库存与单据记录已同步更新</p><div class="document-success-number"><span>{{ savedDocumentTitle }}号</span><strong>{{ savedDocumentNo }}</strong></div></div>
      <template #footer><div class="document-success-actions"><el-button @click="successDialog = false">完成</el-button><el-button type="primary" @click="printSavedDocument">打印{{ savedDocumentTitle }}</el-button></div></template>
    </el-dialog>
  </div>
</template>

<style scoped>
@page { size: 297mm 210mm; margin: 0; }
.document-card { overflow: hidden; }
.stock-document-page.embedded { padding: 0; .document-card { border: 0; border-radius: 0; box-shadow: none; } .document-sheet { margin-top: 4px; } }
.document-card-head { display: flex; align-items: center; justify-content: space-between; gap: 24px; h3 { margin: 0; } }
.order-hint { margin: 6px 0 0; color: var(--el-text-color-secondary); font-size: 13px; }
.direction-switch { flex: none; align-self: center; }
.document-sheet { margin: 24px; padding: 28px 32px; border: 1px solid var(--el-border-color); background: var(--el-bg-color); }
.document-head { display: grid; grid-template-columns: repeat(12, 1fr); align-items: center; height: 64px; margin-bottom: 22px; h1 { grid-column: 5 / 9; margin: 0; font-size: 32px; letter-spacing: .35em; text-indent: .35em; color: var(--el-text-color-primary); text-align: center; } }
.head-brand { grid-column: 1 / 4; justify-self: start; }
.document-number { grid-column: 11 / 13; justify-self: start; display: flex; align-items: baseline; gap: 8px; font-size: 30px; .no-label { font-family: FangSong, "FangSong_GB2312", "仿宋", "仿宋_GB2312", serif; } strong { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 16px; } }
.document-meta { display: grid; grid-template-columns: 1.2fr 1fr 1fr; gap: 14px 20px; margin-bottom: 20px; font-size: 16px; }
.document-meta label, .document-footer-fields label { display: grid; grid-template-columns: auto 1fr; align-items: center; gap: 10px; > span { white-space: nowrap; color: var(--el-text-color-regular); } }
.address-field { grid-column: 1 / -1; }
.line-actions { display: flex; align-items: center; justify-content: space-between; margin: 14px 0 10px; font-weight: 600; }
.document-lines :deep(.el-input-number) { width: 100%; }
.doc-table { width: 100%; border-collapse: collapse; table-layout: fixed; border: 2px solid var(--el-border-color); th, td { border: 1px solid var(--el-border-color); padding: 6px 10px; font-size: 15px; color: var(--el-text-color-primary); word-break: break-all; vertical-align: middle; } th { height: 40px; font-weight: 700; } tbody td, tfoot td { height: 42px; } tfoot td { font-weight: 700; } .col-idx { width: 5.5%; } .col-qty { width: 13%; } .col-unit { width: 6.5%; } .col-price, .col-sub { width: 12.5%; } .col-remark { width: 11.5%; } }
.ta-c { text-align: center; } .ta-l { text-align: left; } .ta-r { text-align: right; }
.document-footer-fields { display: grid; grid-template-columns: 1fr; gap: 20px; margin-top: 20px; }
.signature-row { display: flex; justify-content: space-between; gap: 32px; margin-top: 30px; color: var(--el-text-color-regular); }
.document-actions, .document-success-actions { display: flex; justify-content: flex-end; gap: 10px; }
.document-actions { padding: 0 24px 24px; }
.document-success-content { display: grid; justify-items: center; padding: 8px 8px 2px; text-align: center; h2 { margin: 0; color: var(--el-text-color-primary); font-size: 22px; } p { margin: 8px 0 18px; color: var(--el-text-color-secondary); } }
.document-success-mark { display: grid; place-items: center; width: 52px; height: 52px; margin-bottom: 16px; border-radius: 50%; color: #fff; background: var(--el-color-success); font-size: 28px; font-weight: 700; box-shadow: 0 8px 24px color-mix(in srgb, var(--el-color-success) 24%, transparent); }
.document-success-number { display: grid; width: 100%; gap: 6px; padding: 14px 16px; border: 1px solid var(--el-border-color-lighter); border-radius: 8px; background: var(--el-fill-color-light); text-align: left; span { color: var(--el-text-color-secondary); font-size: 12px; } strong { color: var(--el-text-color-primary); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 16px; word-break: break-all; } }
.print-only { display: none; }
@media (max-width: 900px) { .document-sheet { margin: 16px; padding: 20px; overflow-x: auto; } .document-head, .document-meta, .document-footer-fields { grid-template-columns: 1fr; height: auto; } .document-head h1, .head-brand, .document-number, .address-field { grid-column: 1; justify-self: start; } .signature-row { flex-direction: column; } }
@media print {
  :global(html), :global(body) { width: var(--erp-print-page-width, 297mm); height: var(--erp-print-page-height, 210mm); margin: 0 !important; overflow: visible !important; background: #fff !important; }
  :global(body *) { visibility: hidden !important; } .document-sheet, .document-sheet * { visibility: visible !important; }
  .document-sheet { --el-border-color: #000; --el-border-color-light: #000; --el-border-color-lighter: #000; --el-table-border-color: #000; --el-table-header-text-color: #000; --el-table-text-color: #000; --el-text-color-primary: #000; --el-text-color-regular: #000; --el-text-color-secondary: #000; --el-fill-color-light: #fff; --el-fill-color-lighter: #fff; position: absolute; top: var(--erp-print-margin, 8mm); left: var(--erp-print-margin, 8mm); width: 277mm; margin: 0; padding: 0; border: 0; overflow: visible; color: #000; background: #fff; transform: scale(var(--erp-print-scale, 1)); transform-origin: top left; print-color-adjust: exact; }
  .no-print, :deep(.no-print) { display: none !important; } .print-only { display: inline !important; color: #000; font-weight: 500; }
  .document-meta { grid-template-columns: 1.2fr 1fr 1fr; } .address-field { grid-column: 1 / -1; } .document-footer-fields { grid-template-columns: 1fr; } .signature-row { flex-direction: row; }
  .document-meta label, .document-footer-fields label { grid-template-columns: auto 1fr; min-height: 32px; border-bottom: 1px solid #d7dce3; }
}
</style>
