<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"
import { api, useLiveRefresh } from "./api"
import DraftUndoBar, { type DraftRecord } from "./components/DraftUndoBar.vue"
import InfoTip from "./components/InfoTip.vue"
import ListToolbar from "./components/ListToolbar.vue"

interface InventoryRow {
  id: number
  sku: string
  name: string
  spec: string
  kind: "PART" | "PRODUCT"
  stock_qty: number
  unit: string
  active: boolean
}

interface AuditRow {
  item_id: number
  sku: string
  name: string
  kind: "PART" | "PRODUCT"
  active: boolean
  stored_stock: number
  ledger_stock: number
  difference: number
  ok: boolean
  audit_note: string | null
}

const loading = ref(false)
const submitting = ref(false)
const savingDraft = ref(false)
const activeTab = ref("stocktake")
const keyword = ref("")
const rows = ref<InventoryRow[]>([])
const auditRows = ref<AuditRow[]>([])
const counts = reactive<Record<number, number | undefined>>({})
const notes = ref("")
const onlyDifferences = ref(false)
const currentDraftId = ref<number | null>(null)
const draftBarRef = ref<InstanceType<typeof DraftUndoBar> | null>(null)

const token = computed(() => keyword.value.trim().toLowerCase())
const filteredRows = computed(() => rows.value.filter(row =>
  row.active && (!token.value || `${row.sku} ${row.name} ${row.spec}`.toLowerCase().includes(token.value))
))
const filteredAuditRows = computed(() => auditRows.value.filter(row =>
  (!onlyDifferences.value || !row.ok)
  && (!token.value || `${row.sku} ${row.name}`.toLowerCase().includes(token.value))
))

function rowDiff(row: any) {
  return Math.round(((counts[row.id] ?? row.stock_qty) - row.stock_qty) * 10000) / 10000
}

function collectDiscrepancies() {
  return rows.value
    .filter(item => item.active)
    .map(item => ({ item, difference: rowDiff(item) }))
    .filter(row => Math.abs(row.difference) > 1e-9)
}

function resetStocktakeForm() {
  Object.keys(counts).forEach(key => delete counts[Number(key)])
  notes.value = ""
  currentDraftId.value = null
}

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    const [inventory, audit] = await Promise.all([
      api("/api/inventory?pageSize=9999&include_inactive=true"),
      api("/api/stock/audit")
    ])
    rows.value = inventory.items || inventory || []
    auditRows.value = audit || []
    if (!silent) draftBarRef.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    if (!silent) loading.value = false
  }
}

function buildStocktakePayload(discrepancies: Array<{ item: InventoryRow, difference: number }>) {
  return {
    items: discrepancies.map(row => ({
      item_id: row.item.id,
      physical_count: counts[row.item.id] ?? row.item.stock_qty
    })),
    notes: notes.value
  }
}

async function saveDraft() {
  const discrepancies = collectDiscrepancies()
  if (!discrepancies.length) {
    ElMessage.info("没有盘点差异，无需保存草稿")
    return
  }
  savingDraft.value = true
  try {
    const payload = buildStocktakePayload(discrepancies)
    const title = `库存盘点（${discrepancies.length} 项）${notes.value.trim() ? ` · ${notes.value.trim()}` : ""}`
    if (currentDraftId.value) {
      await api(`/api/drafts/${currentDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({ title, payload })
      })
    } else {
      const created = await api<DraftRecord>("/api/drafts", {
        method: "POST",
        body: JSON.stringify({ entry_type: "STOCKTAKE", title, payload })
      })
      currentDraftId.value = created.id
    }
    ElMessage.success("盘点草稿已保存")
    draftBarRef.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    savingDraft.value = false
  }
}

async function submit() {
  const discrepancies = collectDiscrepancies()
  if (!discrepancies.length) {
    ElMessage.info("没有盘点差异，无需调整")
    return
  }
  submitting.value = true
  try {
    const payload = buildStocktakePayload(discrepancies)
    let result: any
    if (currentDraftId.value) {
      const title = `库存盘点（${discrepancies.length} 项）${notes.value.trim() ? ` · ${notes.value.trim()}` : ""}`
      await api(`/api/drafts/${currentDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({ title, payload })
      })
      const submitted = await api<{ result: any }>(`/api/drafts/${currentDraftId.value}/submit`, {
        method: "POST"
      })
      result = submitted.result
    } else {
      result = await api("/api/stock/stocktake", {
        method: "POST",
        body: JSON.stringify(payload)
      })
    }
    ElMessage.success(`盘点完成，调整 ${discrepancies.length} 项，生成 ${result?.transactions?.length || 0} 张流水`)
    resetStocktakeForm()
    await load()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    submitting.value = false
  }
}

function applyDraft(draft: DraftRecord) {
  activeTab.value = "stocktake"
  resetStocktakeForm()
  currentDraftId.value = draft.id
  const items = Array.isArray(draft.payload?.items) ? draft.payload.items : []
  for (const line of items) {
    if (line?.item_id != null) {
      counts[Number(line.item_id)] = Number(line.physical_count)
    }
  }
  notes.value = String(draft.payload?.notes || "")
}

async function onDraftUndone() {
  await load()
}

async function onDraftSubmitted() {
  resetStocktakeForm()
  await load()
}

onMounted(() => load())
useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <ListToolbar v-model="keyword" placeholder="搜索SKU、名称" :loading="loading" @refresh="load" />

    <el-tabs v-model="activeTab" class="content-card">
      <el-tab-pane label="库存盘点" name="stocktake">
        <!-- <el-alert
          class="list-page-alert"
          title="录入实物数量后提交盘点；盘盈生成 MANUAL_IN，盘亏生成 MANUAL_OUT。"
          type="info"
          :closable="false"
          show-icon
        /> -->
        <div class="card-head">
          <h3>库存盘点</h3>
        </div>
        <DraftUndoBar
          ref="draftBarRef"
          :entry-types="['STOCKTAKE']"
          @edit-draft="applyDraft"
          @undone="onDraftUndone"
          @submitted="onDraftSubmitted"
        />
        <el-table v-loading="loading" :data="filteredRows" row-key="id" empty-text="暂无库存">
          <el-table-column label="SKU" prop="sku" width="140" />
          <el-table-column label="名称" prop="name" min-width="120" />
          <el-table-column label="类型" width="90">
            <template #default="{ row }">{{ row.kind === "PART" ? "零件" : "产品" }}</template>
          </el-table-column>
          <el-table-column label="规格" prop="spec" width="120" />
          <el-table-column label="系统库存" prop="stock_qty" width="100" align="right" />
          <el-table-column label="实物盘点" width="140">
            <template #default="{ row }">
              <el-input-number
                v-model="counts[row.id]"
                :placeholder="String(row.stock_qty)"
                :controls="false"
                :precision="row.kind === 'PRODUCT' ? 0 : undefined"
                :min="0"
                size="small"
                style="width:100%"
              />
            </template>
          </el-table-column>
          <el-table-column label="差异" width="90" align="right">
            <template #default="{ row }">
              <span :style="{ color: rowDiff(row) !== 0 ? 'var(--el-color-danger)' : '' }">
                {{ rowDiff(row) }}
              </span>
            </template>
          </el-table-column>
        </el-table>
        <div style="margin-top:16px;display:flex;gap:12px;align-items:center">
          <el-input v-model="notes" placeholder="盘点备注" style="max-width:300px" />
          <el-button :loading="savingDraft" @click="saveDraft">存为草稿</el-button>
          <el-button type="primary" :loading="submitting" @click="submit">提交盘点</el-button>
        </div>
      </el-tab-pane>

      <el-tab-pane label="系统库存对账" name="audit">
        <div class="card-head">
          <h3>
            系统库存对账
            <InfoTip content="只读比较系统库存与主库存流水，不会自动修改库存；发现差异后请人工盘点。" />
          </h3>
          <el-checkbox v-model="onlyDifferences">只显示差异</el-checkbox>
        </div>
        <el-table v-loading="loading" :data="filteredAuditRows" row-key="item_id" empty-text="暂无库存">
          <el-table-column label="SKU" prop="sku" width="140" />
          <el-table-column label="名称" prop="name" min-width="140" />
          <el-table-column label="类型" width="90">
            <template #default="{ row }">{{ row.kind === "PART" ? "零件" : "产品" }}</template>
          </el-table-column>
          <el-table-column label="启用" width="70" align="center">
            <template #default="{ row }">
              <el-tag v-if="!row.active" type="info" size="small">停用</el-tag>
              <span v-else>—</span>
            </template>
          </el-table-column>
          <el-table-column label="系统库存" prop="stored_stock" width="110" align="right" />
          <el-table-column label="流水库存" prop="ledger_stock" width="110" align="right" />
          <el-table-column label="差异" prop="difference" width="100" align="right" />
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <el-tag :type="row.ok ? 'success' : 'danger'">{{ row.ok ? "一致" : "有差异" }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="说明" min-width="220">
            <template #default="{ row }">{{ row.audit_note || "—" }}</template>
          </el-table-column>
        </el-table>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
