<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, ref } from "vue"
import { api, formatDate, money, productQty, qty, stockQty, useLiveRefresh } from "./api"

const loading = ref(true), todoFilter = ref("all")
const data = ref<any>({ metrics: {}, low_stock_items: [], todos: { purchase: [], production: [], shipping: [] }, orders: [], receivables: [] })
const activeOrders = computed(() => (data.value.orders || []).filter((o: any) => !["FULFILLED", "CANCELLED"].includes(o.status)))
const orderHasRisk = (o: any) => !o.eta_reliable || (o.estimated_completion_at ? o.estimated_completion_at.slice(0, 10) > o.required_date : false)
function dueMeta(v: string) {
  const due = new Date(`${v}T00:00:00`), t = new Date(); t.setHours(0, 0, 0, 0)
  const days = Math.round((+due - +t) / 86400000)
  if (days < 0) return { days, label: `逾期 ${Math.abs(days)} 天`, type: "danger" }
  if (days === 0) return { days, label: "今天到期", type: "warning" }
  return days === 1 ? { days, label: "明天到期", type: "primary" } : { days, label: `剩余 ${days} 天`, type: "info" }
}
const metrics = computed(() => [
  { label: "进行中订单", icon: "Tickets", value: activeOrders.value.length },
  { label: "七天内到期", icon: "Timer", value: activeOrders.value.filter((o: any) => { const d = dueMeta(o.required_date).days; return d >= 0 && d <= 7 }).length },
  { label: "延期 / ETA 风险", icon: "Warning", value: activeOrders.value.filter((o: any) => dueMeta(o.required_date).days < 0 || orderHasRisk(o)).length },
  { label: "待生产", icon: "Tools", value: (data.value.todos.production || []).reduce((s: number, r: any) => s + Number(r.total_production_required || 0), 0) },
  { label: "待采购原料", icon: "ShoppingCart", value: (data.value.todos.purchase || []).length },
  { label: "应收未收", icon: "Money", value: (data.value.receivables || []).filter((r: any) => r.status !== "CANCELLED").reduce((s: number, r: any) => s + Number(r.remaining_amount ?? 0), 0), money: true }
])
const todoTypeMeta: Record<string, { label: string; type: string }> = { purchase: { label: "采购零件", type: "warning" }, production: { label: "生产产品", type: "primary" }, shipping: { label: "产品出库", type: "success" } }
const allTodoRows = computed(() => [
  ...(data.value.todos.purchase || []).map((r: any) => ({ ...r, taskType: "purchase", title: `${r.sku} · ${r.name}`, summary: `待购买 ${qty(r.shortage_quantity)} ${r.unit}，涉及 ${r.involved_products || "产品需求"}` })),
  ...(data.value.todos.production || []).map((r: any) => ({ ...r, taskType: "production", title: `${r.sku} · ${r.name}`, summary: `待生产 ${productQty(r.total_production_required)} ${r.unit}，已排产 ${productQty(r.scheduled_quantity)}` })),
  ...(data.value.todos.shipping || []).map((r: any) => ({ ...r, taskType: "shipping", title: `${r.order_no} · ${r.customer_name}`, summary: r.lines?.map((l: any) => `${l.name} ${productQty(l.remaining_quantity)}`).join("、") }))
])
const activeTodoRows = computed(() => allTodoRows.value.filter((r: any) => todoFilter.value === "all" ? true : todoFilter.value === "overdue" ? (r.required_date && dueMeta(r.required_date).days < 0) : r.taskType === todoFilter.value))
const todoRoute = (r: any) => r.taskType === "purchase" ? "/lite-purchase/requirements" : r.taskType === "production" ? "/lite-production/schedule" : "/lite-orders/list"

async function load(silent = false) {
  if (!silent) loading.value = true
  try { const [d, o, rec] = await Promise.all([api("/api/dashboard"), api("/api/orders"), api("/api/finance/receivables")]); data.value = { ...d, orders: o, receivables: rec } }
  catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
onMounted(load); useLiveRefresh(() => load(true))
</script>

<template>
  <div v-loading="loading" class="erp-page">
    <section class="metric-grid">
      <div v-for="m in metrics" :key="m.label" class="metric-card"><div><div class="metric-label">{{ m.label }}</div><div class="metric-value">{{ m.money ? money(m.value) : productQty(m.value) }}</div></div><div class="metric-icon"><el-icon><component :is="m.icon" /></el-icon></div></div>
    </section>
    <section class="content-card dashboard-todos">
      <div class="card-head">
        <div><h3>业务待办</h3></div>
        <div class="todo-filter">
          <el-select v-model="todoFilter" aria-label="筛选备货任务" style="width:150px"><el-option label="全部任务" value="all" /><el-option label="待采购" value="purchase" /><el-option label="待生产" value="production" /><el-option label="待出库" value="shipping" /><el-option label="只看逾期" value="overdue" /></el-select>
          <router-link to="/lite-orders/list">全部客单</router-link>
        </div>
      </div>
      <el-table :data="activeTodoRows" empty-text="当前没有符合条件的业务待办">
        <el-table-column label="待办对象" min-width="250"><template #default="{ row }"><span>{{ row.title }}</span></template></el-table-column>
        <el-table-column label="交付时限" width="210"><template #default="{ row }"><div v-if="row.required_date" class="due-cell"><span>{{ row.required_date }}</span><el-tag :type="dueMeta(row.required_date).type as any" effect="light" size="small">{{ dueMeta(row.required_date).label }}</el-tag></div><span v-else class="muted">按汇总需求处理</span></template></el-table-column>
        <el-table-column label="任务" width="110"><template #default="{ row }"><el-tag :type="todoTypeMeta[row.taskType].type as any" effect="plain" size="small">{{ todoTypeMeta[row.taskType].label }}</el-tag></template></el-table-column>
        <el-table-column label="任务内容" min-width="260"><template #default="{ row }">{{ row.summary || '系统正在自动计算' }}</template></el-table-column>
        <el-table-column label="处理" width="110" fixed="right"><template #default="{ row }"><router-link class="todo-action" :to="todoRoute(row)">去处理</router-link></template></el-table-column>
      </el-table>
    </section>
    <section class="dashboard-grid dashboard-lower-grid">
      <div class="content-card">
        <div class="card-head"><h3>近期客户订单</h3><router-link to="/lite-orders/list">查看订单</router-link></div>
        <el-table :data="activeOrders.slice(0, 8)" empty-text="当前没有进行中的客户订单">
          <el-table-column label="订单 / 客户" min-width="210"><template #default="{ row }"><div class="sku-cell"><strong>{{ row.order_no }}</strong><span>{{ row.customer_name }}</span></div></template></el-table-column>
          <el-table-column label="要求交期" width="160"><template #default="{ row }"><div class="due-cell"><span>{{ row.required_date }}</span><el-tag :type="dueMeta(row.required_date).type as any" size="small">{{ dueMeta(row.required_date).label }}</el-tag></div></template></el-table-column>
          <el-table-column label="预计可交" width="150"><template #default="{ row }">{{ formatDate(row.estimated_completion_at) }}</template></el-table-column>
          <el-table-column label="风险" min-width="150"><template #default="{ row }"><el-tag :type="orderHasRisk(row) ? 'warning' : 'success'" size="small" effect="plain">{{ orderHasRisk(row) ? (row.eta_note || '需要关注') : '交期正常' }}</el-tag></template></el-table-column>
        </el-table>
      </div>
      <div class="dashboard-side-stack">
        <div class="content-card">
          <div class="card-head"><h3>快捷开单</h3></div>
          <div class="card-body quick-actions">
            <router-link class="quick-action" to="/lite-stock-documents/list"><strong>库存单据</strong><span>开入库单或开出库单</span></router-link>
            <router-link class="quick-action" to="/lite-stock-documents/history"><strong>查看库存流水</strong><span>按时间追溯库存变化</span></router-link>
            <router-link class="quick-action" to="/lite-orders/documents"><strong>查看销售单据</strong><span>订单出库与客户退货记录</span></router-link>
            <router-link class="quick-action" to="/lite-orders/list"><strong>新建客户订单</strong><span>录入客户需求与交期</span></router-link>
          </div>
        </div>
        <div class="content-card">
          <div class="card-head"><h3>库存预警</h3><router-link :to="{ path: '/lite-inventory/overview', query: { tab: 'materials' } }">库存详情</router-link></div>
          <div v-if="!data.low_stock_items.length" class="empty-state">当前没有低库存物料</div>
          <el-table v-else :data="data.low_stock_items" :show-header="false">
            <el-table-column min-width="150"><template #default="{ row }"><div class="sku-cell"><strong>{{ row.name }}</strong><span>{{ row.sku }}</span></div></template></el-table-column>
            <el-table-column width="125" align="right"><template #default="{ row }"><b class="number-negative">{{ stockQty(row.stock_qty, row.kind === 'PRODUCT') }}</b><span class="muted"> / {{ stockQty(row.min_stock, row.kind === 'PRODUCT') }}</span></template></el-table-column>
          </el-table>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>.card-head a, .todo-action { color: var(--el-color-primary); font-size: 12px; text-decoration: none; }</style>
