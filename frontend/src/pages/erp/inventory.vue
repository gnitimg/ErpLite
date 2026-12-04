<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, reactive, ref, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import { api, money, productQty, stockQty, useLiveRefresh } from "./api"
import DraftUndoBar, { type DraftRecord } from "./components/DraftUndoBar.vue"
import ListToolbar from "./components/ListToolbar.vue"
import { submitDraftOrApi, upsertDraft } from "./composables/useErp"

const loading = ref(false), saving = ref(false), filterDrawer = ref(false), inboundDrawer = ref(false)
const route = useRoute(), router = useRouter(), rows = ref<any[]>([]), activePart = ref<any>(null)
const draftBar = ref<InstanceType<typeof DraftUndoBar> | null>(null), editingDraftId = ref<number | null>(null)
const keyword = ref(""), filters = reactive({ stockStatus: "" }), inboundForm = reactive({ quantity: 1, unit_cost: 0, notes: "" })
const activeKind = ref<"PART" | "PRODUCT">(route.query.tab === "products" ? "PRODUCT" : "PART")
const routeKind = computed(() => String(route.meta.inventoryKind || "PART")), showKindTabs = computed(() => routeKind.value === "ALL")
const kind = computed<"PART" | "PRODUCT">(() => showKindTabs.value ? activeKind.value : (routeKind.value === "PRODUCT" ? "PRODUCT" : "PART"))
const pageTitle = computed(() => showKindTabs.value ? "库存总览" : kind.value === "PRODUCT" ? "成品库存" : "原料库存")
const displayQty = (v: number) => stockQty(v, kind.value === "PRODUCT")
const gapValue = (r: any) => Math.max(Number(r.shortage_qty || 0), 0)
const stockLevelPercent = (r: any) => { const st = Math.max(Number(r.stock_qty || 0), 0), sf = Math.max(Number(r.min_stock || 0), 0); return sf <= 0 ? (st > 0 ? 100 : 0) : Math.round(Math.min(100, st / sf * 100)) }
const stockLevelLabel = (r: any) => r.low_stock ? "低于安全线" : Number(r.stock_qty) === Number(r.min_stock) ? "达安全线" : "充足"

async function load(silent = false) {
  if (!silent) loading.value = true
  const p = new URLSearchParams({ kind: kind.value })
  if (filters.stockStatus) p.set("stock_status", filters.stockStatus)
  if (keyword.value.trim()) p.set("keyword", keyword.value.trim())
  try { rows.value = await api(`/api/inventory?${p}`) } catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
const selectKind = (v: string | number) => router.replace({ query: { ...route.query, tab: v === "PRODUCT" ? "products" : "materials" } })
function openInbound(row: any) {
  editingDraftId.value = null; activePart.value = row
  Object.assign(inboundForm, { quantity: Number(row.shortage_qty) > 0 ? Number(row.shortage_qty) : 1, unit_cost: Number(row.cost_price || 0), notes: Number(row.shortage_qty) > 0 ? `补足当前订单生产缺口 ${displayQty(row.shortage_qty)} ${row.unit}` : "原料快捷入库" })
  inboundDrawer.value = true
}
async function editFromDraft(draft: DraftRecord) {
  if (draft.entry_type !== "STOCK_INBOUND") return ElMessage.info("出库草稿请在库存流水页面编辑，或直接点击列表中的「直接提交」")
  const p = draft.payload || {}, itemId = Number(p.item_id)
  let item = rows.value.find(r => r.id === itemId) || await api<any[]>("/api/inventory?kind=PART").then(xs => xs.find(r => r.id === itemId)).catch(() => undefined)
  if (!item) return ElMessage.warning("未找到对应的物料")
  editingDraftId.value = draft.id; activePart.value = item
  Object.assign(inboundForm, { quantity: Number(p.quantity ?? 1), unit_cost: Number(p.unit_cost ?? item.cost_price ?? 0), notes: p.notes || "" })
  inboundDrawer.value = true
}
async function handleInbound(asDraft: boolean) {
  if (!activePart.value) return
  if (Number(inboundForm.quantity) <= 0) return ElMessage.warning("入库数量必须大于 0")
  const payload = { item_id: activePart.value.id, quantity: Number(inboundForm.quantity), unit_cost: Number(inboundForm.unit_cost), notes: inboundForm.notes, consume_bom: false }
  const title = `原料入库（${activePart.value.name} × ${payload.quantity}）`
  saving.value = true
  try {
    if (asDraft) { await upsertDraft(editingDraftId.value, "STOCK_INBOUND", title, payload); ElMessage.success("草稿已保存") }
    else { await submitDraftOrApi(editingDraftId.value, title, payload, "/api/stock/inbound"); ElMessage.success("原料已入库，入库单和缺口数量已自动更新"); await load() }
    inboundDrawer.value = false; editingDraftId.value = null; await draftBar.value?.reload()
  } catch (e: any) { ElMessage.error(e.message) } finally { saving.value = false }
}
onMounted(load); watch(kind, () => { filters.stockStatus = ""; load() })
watch(() => route.query.tab, v => { if (showKindTabs.value) activeKind.value = v === "products" ? "PRODUCT" : "PART" })
useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <ListToolbar v-model="keyword" placeholder="搜索物料编码、名称或规格" :filter-count="Number(Boolean(filters.stockStatus))" :loading="loading" @search="load" @filter="filterDrawer = true" @refresh="load" />
    <DraftUndoBar ref="draftBar" :entry-types="['STOCK_INBOUND', 'STOCK_OUTBOUND']" @edit-draft="editFromDraft" @undone="load()" @submitted="load()" />
    <div class="content-card">
      <div class="card-head inventory-card-head">
        <h3>{{ pageTitle }}</h3>
        <div v-if="showKindTabs" class="inventory-head-actions"><el-segmented v-model="activeKind" :options="[{ label: '原料', value: 'PART' }, { label: '成品', value: 'PRODUCT' }]" class="inventory-kind-switch" @change="selectKind" /></div>
      </div>
      <el-table v-loading="loading" :data="rows">
        <el-table-column label="物料" min-width="210"><template #default="{ row }"><div class="sku-cell"><strong>{{ row.name }}</strong><span class="mono">{{ row.sku }} · {{ row.spec || '无规格' }}</span></div></template></el-table-column>
        <el-table-column label="实时结存" :width="kind === 'PRODUCT' ? 170 : 125" align="right">
          <template #default="{ row }">
            <div><b :class="row.low_stock ? 'number-negative' : 'number-positive'">{{ displayQty(row.stock_qty) }}</b> {{ row.unit }}</div>
            <div v-if="kind === 'PRODUCT' && (Number(row.semi_finished_qty) > 0 || Number(row.processing_qty) > 0)" class="wip-badges">
              <el-tag v-if="Number(row.semi_finished_qty) > 0" size="small" type="info" effect="plain">半成品 {{ productQty(row.semi_finished_qty) }}</el-tag>
              <el-tag v-if="Number(row.processing_qty) > 0" size="small" type="warning" effect="plain">外协在途 {{ productQty(row.processing_qty) }}</el-tag>
            </div>
          </template>
        </el-table-column>
        <el-table-column v-if="kind === 'PRODUCT'" label="客单预留" width="105" align="right"><template #default="{ row }">{{ productQty(row.reserved_qty) }}</template></el-table-column>
        <el-table-column v-if="kind === 'PRODUCT'" label="可用库存" width="105" align="right"><template #default="{ row }"><b :class="row.available_qty > 0 ? 'number-positive' : ''">{{ productQty(Math.max(row.available_qty, 0)) }}</b></template></el-table-column>
        <el-table-column width="125" align="right">
          <template #header><span>{{ kind === 'PRODUCT' ? '待生产' : '采购缺口' }}</span><el-tooltip content="按全部未完成订单汇总；0 表示当前无需补充，大于 0 表示仍需生产或采购。" placement="top"><el-icon class="column-help"><QuestionFilled /></el-icon></el-tooltip></template>
          <template #default="{ row }"><b :class="gapValue(row) > 0 ? 'number-negative' : ''">{{ displayQty(gapValue(row)) }}</b> {{ row.unit }}</template>
        </el-table-column>
        <el-table-column label="安全库存" width="100" align="right"><template #default="{ row }">{{ displayQty(row.min_stock) }}</template></el-table-column>
        <el-table-column label="库存水位" min-width="180"><template #default="{ row }"><div class="stock-meter"><div class="stock-meter-label"><span>{{ stockLevelLabel(row) }}</span><span>{{ stockLevelPercent(row) }}%</span></div><el-progress :percentage="stockLevelPercent(row)" :show-text="false" :stroke-width="6" :color="row.low_stock ? '#e05757' : '#39aa7b'" /></div></template></el-table-column>
        <el-table-column label="参考成本" width="110" align="right"><template #default="{ row }">{{ money(row.cost_price) }}</template></el-table-column>
        <el-table-column label="库存金额" width="125" align="right"><template #default="{ row }"><strong>{{ money(row.stock_qty * row.cost_price) }}</strong></template></el-table-column>
        <el-table-column v-if="kind === 'PART'" label="操作" width="90" fixed="right"><template #default="{ row }"><el-button link type="primary" @click="openInbound(row)">入库</el-button></template></el-table-column>
      </el-table>
    </div>

    <el-drawer v-model="filterDrawer" title="筛选库存" size="min(420px, 92vw)">
      <el-form label-position="top">
        <el-form-item label="库存状态"><el-select v-model="filters.stockStatus" clearable placeholder="全部状态" style="width:100%"><el-option label="库存预警" value="LOW" /><el-option label="库存正常" value="NORMAL" /></el-select></el-form-item>
        <div class="filter-drawer-footer"><el-button @click="filters.stockStatus = ''; filterDrawer = false; load()">重置</el-button><el-button type="primary" @click="filterDrawer = false; load()">应用筛选</el-button></div>
      </el-form>
    </el-drawer>

    <el-drawer v-model="inboundDrawer" title="原料快捷入库" size="min(520px, 96vw)" @closed="editingDraftId = null">
      <el-descriptions v-if="activePart" :column="1" border>
        <el-descriptions-item label="原料">{{ activePart.sku }} · {{ activePart.name }}</el-descriptions-item>
        <el-descriptions-item label="当前库存">{{ displayQty(activePart.stock_qty) }} {{ activePart.unit }}</el-descriptions-item>
        <el-descriptions-item label="生产所需">{{ displayQty(activePart.order_required_qty) }} {{ activePart.unit }}</el-descriptions-item>
        <el-descriptions-item label="当前缺口"><b :class="gapValue(activePart) > 0 ? 'number-negative' : ''">{{ displayQty(gapValue(activePart)) }} {{ activePart.unit }}</b></el-descriptions-item>
      </el-descriptions>
      <el-form label-position="top" style="margin-top:16px"><div class="form-grid">
        <el-form-item label="本次入库数量" required><el-input-number v-model="inboundForm.quantity" :min="0.001" :precision="3" :controls="false" style="width:100%" /></el-form-item>
        <el-form-item label="入库单位成本"><el-input-number v-model="inboundForm.unit_cost" :min="0" :precision="2" :controls="false" style="width:100%" /></el-form-item>
        <el-form-item label="备注" class="span-2"><el-input v-model="inboundForm.notes" type="textarea" :rows="2" /></el-form-item>
      </div></el-form>
      <div class="drawer-footer"><el-button @click="inboundDrawer = false">取消</el-button><el-button :loading="saving" @click="handleInbound(true)">存为草稿</el-button><el-button type="primary" :loading="saving" @click="handleInbound(false)">确认入库并生成入库单</el-button></div>
    </el-drawer>
  </div>
</template>

<style scoped>
.wip-badges { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 4px; margin-top: 4px; }
.inventory-card-head { align-items: center; }
.inventory-head-actions { display: flex; align-items: center; gap: 14px; margin-left: auto; }
.inventory-kind-switch { width: 128px; min-width: 128px; max-width: 128px; margin: 0; align-self: center; flex: none; }
.column-help { margin-left: 5px; color: var(--el-text-color-secondary); vertical-align: -2px; cursor: help; }
</style>
