<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"
import { api, useLiveRefresh } from "./api"
import DraftUndoBar, { type DraftRecord } from "./components/DraftUndoBar.vue"
import InfoTip from "./components/InfoTip.vue"
import ListToolbar from "./components/ListToolbar.vue"
import { submitDraftOrApi, upsertDraft } from "./composables/useErp"

interface InventoryRow { id: number; sku: string; name: string; spec: string; kind: "PART" | "PRODUCT"; stock_qty: number; unit: string; active: boolean }
interface AuditRow { item_id: number; sku: string; name: string; kind: "PART" | "PRODUCT"; active: boolean; stored_stock: number; ledger_stock: number; difference: number; ok: boolean; audit_note: string | null }

const loading = ref(false), busy = ref(false), activeTab = ref("stocktake"), keyword = ref("")
const rows = ref<InventoryRow[]>([]), auditRows = ref<AuditRow[]>([]), counts = reactive<Record<number, number | undefined>>({}), notes = ref(""), onlyDifferences = ref(false)
const currentDraftId = ref<number | null>(null), draftBarRef = ref<InstanceType<typeof DraftUndoBar> | null>(null)
const token = computed(() => keyword.value.trim().toLowerCase())
const filteredRows = computed(() => rows.value.filter(r => r.active && (!token.value || `${r.sku} ${r.name} ${r.spec}`.toLowerCase().includes(token.value))))
const filteredAuditRows = computed(() => auditRows.value.filter(r => (!onlyDifferences.value || !r.ok) && (!token.value || `${r.sku} ${r.name}`.toLowerCase().includes(token.value))))
const rowDiff = (r: any) => Math.round(((counts[r.id] ?? r.stock_qty) - r.stock_qty) * 10000) / 10000
const collectDiscrepancies = () => rows.value.filter(i => i.active).map(i => ({ item: i, difference: rowDiff(i) })).filter(r => Math.abs(r.difference) > 1e-9)
const resetForm = () => { Object.keys(counts).forEach(k => delete counts[Number(k)]); notes.value = ""; currentDraftId.value = null }

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    const [inv, audit] = await Promise.all([api("/api/inventory?pageSize=9999&include_inactive=true"), api("/api/stock/audit")])
    rows.value = inv.items || inv || []; auditRows.value = audit || []
    if (!silent) draftBarRef.value?.reload()
  } catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
async function handleStocktake(asDraft: boolean) {
  const disc = collectDiscrepancies(); if (!disc.length) return ElMessage.info(asDraft ? "没有盘点差异，无需保存草稿" : "没有盘点差异，无需调整")
  const payload = { items: disc.map(r => ({ item_id: r.item.id, physical_count: counts[r.item.id] ?? r.item.stock_qty })), notes: notes.value }
  const title = `库存盘点（${disc.length} 项）${notes.value.trim() ? ` · ${notes.value.trim()}` : ""}`
  busy.value = true
  try {
    if (asDraft) {
      const res = await upsertDraft(currentDraftId.value, "STOCKTAKE", title, payload)
      if (!currentDraftId.value && res?.id) currentDraftId.value = res.id
      ElMessage.success("盘点草稿已保存"); draftBarRef.value?.reload()
    } else {
      const out = await submitDraftOrApi(currentDraftId.value, title, payload, "/api/stock/stocktake")
      const res = out?.result ?? out
      ElMessage.success(`盘点完成，调整 ${disc.length} 项，生成 ${res?.transactions?.length || 0} 张流水`)
      resetForm(); await load()
    }
  } catch (e: any) { ElMessage.error(e.message) } finally { busy.value = false }
}
function applyDraft(draft: DraftRecord) {
  activeTab.value = "stocktake"; resetForm(); currentDraftId.value = draft.id
  for (const l of (Array.isArray(draft.payload?.items) ? draft.payload.items : [])) if (l?.item_id != null) counts[Number(l.item_id)] = Number(l.physical_count)
  notes.value = String(draft.payload?.notes || "")
}
onMounted(() => load()); useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <ListToolbar v-model="keyword" placeholder="搜索SKU、名称" :loading="loading" @refresh="load" />
    <el-tabs v-model="activeTab" class="content-card">
      <el-tab-pane label="库存盘点" name="stocktake">
        <div class="card-head"><h3>库存盘点</h3></div>
        <DraftUndoBar ref="draftBarRef" :entry-types="['STOCKTAKE']" @edit-draft="applyDraft" @undone="load()" @submitted="resetForm(); load()" />
        <el-table v-loading="loading" :data="filteredRows" row-key="id" empty-text="暂无库存">
          <el-table-column label="SKU" prop="sku" width="140" /><el-table-column label="名称" prop="name" min-width="120" />
          <el-table-column label="类型" width="90"><template #default="{ row }">{{ row.kind === "PART" ? "零件" : "产品" }}</template></el-table-column>
          <el-table-column label="规格" prop="spec" width="120" /><el-table-column label="系统库存" prop="stock_qty" width="100" align="right" />
          <el-table-column label="实物盘点" width="140"><template #default="{ row }"><el-input-number v-model="counts[row.id]" :placeholder="String(row.stock_qty)" :controls="false" :precision="row.kind === 'PRODUCT' ? 0 : undefined" :min="0" size="small" style="width:100%" /></template></el-table-column>
          <el-table-column label="差异" width="90" align="right"><template #default="{ row }"><span :style="{ color: rowDiff(row) !== 0 ? 'var(--el-color-danger)' : '' }">{{ rowDiff(row) }}</span></template></el-table-column>
        </el-table>
        <div style="margin-top:16px;display:flex;gap:12px;align-items:center">
          <el-input v-model="notes" placeholder="盘点备注" style="max-width:300px" />
          <el-button :loading="busy" @click="handleStocktake(true)">存为草稿</el-button>
          <el-button type="primary" :loading="busy" @click="handleStocktake(false)">提交盘点</el-button>
        </div>
      </el-tab-pane>
      <el-tab-pane label="系统库存对账" name="audit">
        <div class="card-head"><h3>系统库存对账<InfoTip content="只读比较系统库存与主库存流水，不会自动修改库存；发现差异后请人工盘点。" /></h3><el-checkbox v-model="onlyDifferences">只显示差异</el-checkbox></div>
        <el-table v-loading="loading" :data="filteredAuditRows" row-key="item_id" empty-text="暂无库存">
          <el-table-column label="SKU" prop="sku" width="140" /><el-table-column label="名称" prop="name" min-width="140" />
          <el-table-column label="类型" width="90"><template #default="{ row }">{{ row.kind === "PART" ? "零件" : "产品" }}</template></el-table-column>
          <el-table-column label="启用" width="70" align="center"><template #default="{ row }"><el-tag v-if="!row.active" type="info" size="small">停用</el-tag><span v-else>—</span></template></el-table-column>
          <el-table-column label="系统库存" prop="stored_stock" width="110" align="right" /><el-table-column label="流水库存" prop="ledger_stock" width="110" align="right" /><el-table-column label="差异" prop="difference" width="100" align="right" />
          <el-table-column label="状态" width="100"><template #default="{ row }"><el-tag :type="row.ok ? 'success' : 'danger'">{{ row.ok ? "一致" : "有差异" }}</el-tag></template></el-table-column>
          <el-table-column label="说明" min-width="220"><template #default="{ row }">{{ row.audit_note || "—" }}</template></el-table-column>
        </el-table>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
