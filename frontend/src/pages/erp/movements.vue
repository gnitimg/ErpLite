<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus"
import { computed, onMounted, reactive, ref, watch } from "vue"
import { useRoute } from "vue-router"
import { api, formatTime, money, stockQty, txLabels, useLiveRefresh } from "./api"
import ListToolbar from "./components/ListToolbar.vue"

const route = useRoute(), loading = ref(false), detailDrawer = ref(false), filterDrawer = ref(false)
const rows = ref<any[]>([]), activeTransaction = ref<any>(null), keyword = ref("")
const filters = reactive({ transactionType: "", dateRange: [] as string[] })
const activeFilterCount = computed(() => Number(Boolean(filters.transactionType)) + Number(filters.dateRange.length === 2))
const REVERSIBLE = new Set(["GENERAL_IN", "GENERAL_OUT", "MANUAL_IN", "MANUAL_OUT", "PURCHASE_IN", "SALE_OUT"])
const quantityText = (item: any, val: number) => stockQty(val, item?.kind === "PRODUCT" || item?.inventory_scope === "SAMPLE")
const canReverse = (row: any) => Boolean(row && row.status !== "REVERSED" && REVERSIBLE.has(row.transaction_type))

async function load(silent = false) {
  if (!silent) loading.value = true
  const p = new URLSearchParams()
  if (keyword.value.trim()) p.set("keyword", keyword.value.trim())
  if (filters.transactionType) p.set("transaction_type", filters.transactionType)
  if (filters.dateRange.length === 2) { p.set("start_date", filters.dateRange[0]); p.set("end_date", filters.dateRange[1]) }
  try { rows.value = await api(`/api/stock/transactions?${p}`) } catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
async function reverseRow(row: any) {
  try {
    await ElMessageBox.confirm(`确认冲销流水 ${row.transaction_no}？冲销后将生成反向流水并回滚对应库存（若为客单出库将同步回退订单履约数量）。`, "确认冲销", { type: "warning", confirmButtonText: "确认冲销", cancelButtonText: "取消" })
    await api(`/api/stock/transactions/${row.id}/reverse`, { method: "POST" }); ElMessage.success(`流水 ${row.transaction_no} 已冲销`)
    if (activeTransaction.value?.id === row.id) detailDrawer.value = false
    await load()
  } catch (e: any) { if (e !== "cancel" && e !== "close") ElMessage.error(e.message) }
}
onMounted(load); useLiveRefresh(() => load(true)); watch(() => route.name, () => load())
</script>

<template>
  <div class="erp-page stock-work-page">
    <ListToolbar v-model="keyword" placeholder="搜索流水号、物料编码/名称或备注" :filter-count="activeFilterCount" :loading="loading" @filter="filterDrawer = true" @refresh="load" @search="load" />
    <div class="content-card">
      <div class="card-head"><h3>库存流水</h3><span>共 {{ rows.length }} 条</span></div>
      <el-table v-loading="loading" :data="rows">
        <el-table-column label="流水号" min-width="220"><template #default="{ row }"><span class="mono">{{ row.transaction_no }}</span><el-tag v-if="row.status === 'REVERSED'" type="danger" size="small" style="margin-left:6px">已冲销</el-tag></template></el-table-column>
        <el-table-column label="发生时间" width="175"><template #default="{ row }"><span class="muted">{{ formatTime(row.occurred_at) }}</span></template></el-table-column>
        <el-table-column label="业务类型" width="120"><template #default="{ row }"><el-tag effect="plain" size="small">{{ txLabels[row.transaction_type] || row.transaction_type }}</el-tag></template></el-table-column>
        <el-table-column label="物料摘要" min-width="300">
          <template #default="{ row }">
            <span>{{ row.lines[0]?.name || '-' }}</span>
            <span v-if="row.lines.length > 1" class="muted"> 等 {{ row.lines.length }} 项</span>
            <el-tag v-else-if="row.lines.length === 1" :type="row.lines[0].quantity_change > 0 ? 'success' : 'warning'" size="small" effect="plain">{{ row.lines[0].quantity_change > 0 ? '入库' : '出库' }} {{ quantityText(row.lines[0], Math.abs(row.lines[0].quantity_change)) }} {{ row.lines[0].unit }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="140" fixed="right"><template #default="{ row }"><el-button link type="primary" @click="activeTransaction = row; detailDrawer = true">详情</el-button><el-button v-if="canReverse(row)" link type="danger" @click="reverseRow(row)">冲销</el-button></template></el-table-column>
      </el-table>
    </div>
    <el-drawer v-model="filterDrawer" title="筛选库存流水" size="min(420px, 92vw)">
      <el-form label-position="top">
        <el-form-item label="业务类型"><el-select v-model="filters.transactionType" clearable placeholder="全部类型" style="width:100%"><el-option v-for="(lbl, k) in txLabels" :key="k" :label="lbl" :value="k" /></el-select></el-form-item>
        <el-form-item label="发生日期"><el-date-picker v-model="filters.dateRange" type="daterange" value-format="YYYY-MM-DD" start-placeholder="开始日期" end-placeholder="结束日期" range-separator="至" style="width:100%" /></el-form-item>
        <div class="filter-drawer-footer"><el-button @click="filters.transactionType = ''; filters.dateRange = []; filterDrawer = false; load()">重置</el-button><el-button type="primary" @click="filterDrawer = false; load()">应用筛选</el-button></div>
      </el-form>
    </el-drawer>
    <el-drawer v-model="detailDrawer" title="库存流水详情" size="min(720px, 96vw)">
      <template v-if="activeTransaction">
        <el-descriptions :column="2" border>
          <el-descriptions-item label="流水号" :span="2"><span class="mono">{{ activeTransaction.transaction_no }}</span><el-tag v-if="activeTransaction.status === 'REVERSED'" type="danger" size="small" style="margin-left:8px">已冲销</el-tag></el-descriptions-item>
          <el-descriptions-item label="业务类型">{{ txLabels[activeTransaction.transaction_type] || activeTransaction.transaction_type }}</el-descriptions-item>
          <el-descriptions-item label="发生时间">{{ formatTime(activeTransaction.occurred_at) }}</el-descriptions-item>
          <el-descriptions-item label="关联客单" :span="2"><span class="mono">{{ activeTransaction.related_order_no || '无' }}</span></el-descriptions-item>
          <el-descriptions-item label="备注" :span="2">{{ activeTransaction.notes || '无' }}</el-descriptions-item>
        </el-descriptions>
        <div class="detail-section-head"><strong>物料流水</strong></div>
        <el-table :data="activeTransaction.lines" border>
          <el-table-column label="物料" min-width="200"><template #default="{ row }"><div class="sku-cell"><strong>{{ row.name }}</strong><span class="mono">{{ row.sku }} · {{ row.kind === 'PRODUCT' ? '产品' : '原料' }}</span></div></template></el-table-column>
          <el-table-column label="方向" width="90"><template #default="{ row }"><el-tag :type="row.quantity_change > 0 ? 'success' : 'warning'" size="small">{{ row.quantity_change > 0 ? '入库' : '出库' }}</el-tag></template></el-table-column>
          <el-table-column label="数量" width="130" align="right"><template #default="{ row }"><b>{{ quantityText(row, Math.abs(row.quantity_change)) }} {{ row.unit }}</b></template></el-table-column>
          <el-table-column label="单位成本" width="120" align="right"><template #default="{ row }">{{ money(row.unit_cost) }}</template></el-table-column>
          <el-table-column label="变动金额" width="130" align="right"><template #default="{ row }">{{ money(Math.abs(row.quantity_change * row.unit_cost)) }}</template></el-table-column>
        </el-table>
      </template>
      <template v-if="activeTransaction && canReverse(activeTransaction)" #footer><el-button @click="detailDrawer = false">关闭</el-button><el-button type="danger" plain @click="reverseRow(activeTransaction)">冲销该流水</el-button></template>
    </el-drawer>
  </div>
</template>
