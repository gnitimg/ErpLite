<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"
import { useRouter } from "vue-router"
import { api, ApiError, formatDate, money, productQty, qty, statusMap, useLiveRefresh } from "./api"
import DraftUndoBar, { type DraftRecord } from "./components/DraftUndoBar.vue"
import ListToolbar from "./components/ListToolbar.vue"
import QuantityInput from "./components/QuantityInput.vue"

const router = useRouter()
const draftBar = ref<InstanceType<typeof DraftUndoBar> | null>(null)
const loading = ref(false)
const saving = ref(false)
const drawer = ref(false)
const editingOrderId = ref<number | null>(null)
const filterDrawer = ref(false)
const workflowDrawer = ref(false)
const workflowLoading = ref(false)
const workflow = ref<any>(null)
const returnHistory = ref<any[]>([])
const returnSaving = ref(false)
const editingReturnDraftId = ref<number | null>(null)
const revertingDraft = ref(false)
type CancelDisposition = "cancel_runs" | "convert_to_replenishment" | "keep_runs"
interface CancelRun { id: number, run_no: string, planned_quantity: number }
interface CancelConflict {
  message: string
  locked_planned_runs: CancelRun[]
  running_runs: CancelRun[]
  options: Array<{ value: CancelDisposition, label: string }>
}

const cancelConflictDialog = ref(false)
const cancelConflict = ref<CancelConflict | null>(null)
const cancelDisposition = ref<CancelDisposition>("cancel_runs")
const cancelSubmitting = ref(false)
const cancelOrder = ref<any>(null)
const activeOrder = ref<any>(null)
const activeDetailTab = ref("overview")
const rows = ref<any[]>([])
const products = ref<any[]>([])
const keyword = ref("")
const filters = reactive({ status: "", dateRange: [] as string[] })
const today = () => new Date().toISOString().slice(0, 10)
const returnForm = reactive({ occurred_date: today(), notes: "", resolution: "REFUND", items: [] as any[] })
function emptyOrderForm() {
  return {
    customer_name: "",
    customer_phone: "",
    customer_address: "",
    order_date: today(),
    required_date: today(),
    notes: "",
    items: [] as any[]
  }
}
const form = reactive(emptyOrderForm())
const total = computed(() => form.items.reduce((sum, line) => sum + Number(line.quantity || 0) * Number(line.unit_price || 0), 0))
const activeFilterCount = computed(() => Number(Boolean(filters.status)) + Number(filters.dateRange.length === 2))
const workflowNextAction = computed(() => {
  const labels: Record<string, string> = {
    CONFIRM: "确认客单后检查产品库存",
    PURCHASE: "采购缺口零件并办理入库",
    PRODUCE: "零件齐套后完成生产入库",
    SHIP: "可按整单、单产品或部分数量出库",
    CONFIGURE_BOM: "补充缺货产品的 BOM 配置"
  }
  if (workflow.value?.status === "FULFILLED") return "订单已全部出库"
  return labels[workflow.value?.next_action] || "系统正在自动计算剩余需求"
})
const orderedQuantity = computed(() => activeOrder.value?.items?.reduce((sum: number, line: any) => sum + Number(line.quantity || 0), 0) || 0)
const activeStatusMeta = computed(() => {
  const nextAction = workflow.value?.next_action
  if (activeOrder.value?.status === "WAITING_MATERIALS") {
    if (nextAction === "PURCHASE") return { label: "零件待购买", type: "warning" }
    if (nextAction === "CONFIGURE_BOM") return { label: "待配置 BOM", type: "danger" }
    if (nextAction === "PRODUCE") return { label: "产品待生产", type: "primary" }
  }
  return statusMap[activeOrder.value?.status] || { label: activeOrder.value?.status || "-", type: "info" }
})

async function load(silent = false) {
  if (!silent) loading.value = true
  const params = new URLSearchParams()
  if (keyword.value.trim()) params.set("keyword", keyword.value.trim())
  if (filters.status) params.set("status", filters.status)
  if (filters.dateRange.length === 2) {
    params.set("start_date", filters.dateRange[0])
    params.set("end_date", filters.dateRange[1])
  }
  try {
    [rows.value, products.value] = await Promise.all([api(`/api/orders?${params}`), api("/api/products")])
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    if (!silent) loading.value = false
  }
}
function applyFilters() {
  filterDrawer.value = false
  load()
}
function resetFilters() {
  filters.status = ""
  filters.dateRange = []
  applyFilters()
}
function canCancelOrder(order: any): boolean {
  if (!order) return false
  if (!["DRAFT", "CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP"].includes(order.status)) return false
  const items = Array.isArray(order.items) ? order.items : []
  return items.every((line: any) => Number(line.shipped_quantity || 0) === 0 && Number(line.replacement_shipped_quantity || 0) === 0)
}
function canRevertToDraft(order: any): boolean {
  if (!order) return false
  if (!["CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP"].includes(order.status)) return false
  const items = Array.isArray(order.items) ? order.items : []
  return items.every((line: any) => Number(line.shipped_quantity || 0) === 0 && Number(line.replacement_shipped_quantity || 0) === 0)
}
function openCreate() {
  editingOrderId.value = null
  Object.assign(form, emptyOrderForm())
  form.items.push({ product_id: undefined, quantity: 1, reference_price: 0, unit_price: 0 })
  drawer.value = true
}
function openEditOrder(row: any) {
  editingOrderId.value = row.id
  Object.assign(form, {
    customer_name: row.customer_name || "",
    customer_phone: row.customer_phone || "",
    customer_address: row.customer_address || "",
    order_date: row.order_date || today(),
    required_date: row.required_date || row.order_date || today(),
    notes: row.notes || "",
    items: (row.items || []).map((line: any) => ({
      product_id: line.product_id,
      quantity: Number(line.quantity || 1),
      reference_price: Number(line.reference_price || 0),
      unit_price: Number(line.unit_price || 0)
    }))
  })
  drawer.value = true
}
function addLine() {
  form.items.push({ product_id: undefined, quantity: 1, reference_price: 0, unit_price: 0 })
}
function productChanged(line: any) {
  const product = products.value.find(x => x.id === line.product_id)
  line.reference_price = product?.sale_price || 0
  line.unit_price = product?.sale_price || 0
}
function disableRequiredDate(value: Date) {
  return value < new Date(`${form.order_date}T00:00:00`)
}
async function save() {
  if (!form.customer_name.trim()) return ElMessage.warning("请输入客户名称")
  if (!form.required_date || form.required_date < form.order_date) return ElMessage.warning("请选择不早于订单日期的要求交期")
  if (!form.items.length || form.items.some(line => !line.product_id || line.quantity <= 0)) return ElMessage.warning("请完整填写产品明细")
  if (saving.value) return
  saving.value = true
  try {
    const editedId = editingOrderId.value
    if (editedId) {
      await api(`/api/orders/${editedId}`, { method: "PUT", body: JSON.stringify(form) })
      ElMessage.success("客单草稿已更新")
    } else {
      await api("/api/orders", { method: "POST", body: JSON.stringify(form) })
      ElMessage.success("客单已创建")
    }
    editingOrderId.value = null
    drawer.value = false
    await load()
    if (editedId && workflowDrawer.value && activeOrder.value?.id === editedId) {
      const refreshed = rows.value.find(r => r.id === editedId)
      if (refreshed) await refreshWorkflow(refreshed, true)
    }
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    saving.value = false
  }
}
function mapReturnItems(row: any, existingItems: any[] = [], preserveInput = false) {
  const existingMap = new Map(existingItems.map(item => [Number(item.order_item_id), item]))
  return (row.items || []).map((line: any) => {
    const prev = preserveInput ? existingMap.get(Number(line.id)) : undefined
    const returnable = Number(line.returnable_quantity || 0)
    return {
      order_item_id: line.id,
      product_name: line.product_name,
      product_sku: line.product_sku,
      unit: products.value.find(product => product.id === line.product_id)?.unit || "件",
      shipped_quantity: Number(line.shipped_quantity || 0),
      replacement_shipped_quantity: Number(line.replacement_shipped_quantity || 0),
      replacement_pending_quantity: Number(line.replacement_pending_quantity || 0),
      returned_quantity: Number(line.returned_quantity || 0),
      returnable_quantity: returnable,
      quantity: prev ? Math.min(Number(prev.quantity || 0), returnable) : 0,
      restock: prev ? Boolean(prev.restock) : true
    }
  })
}
async function loadWorkflow(row: any, options: { silent?: boolean, preserveState?: boolean } = {}) {
  const { silent = false, preserveState = false } = options
  activeOrder.value = row
  if (!preserveState) {
    activeDetailTab.value = "overview"
    editingReturnDraftId.value = null
  }
  workflowDrawer.value = true
  if (!silent) workflowLoading.value = true
  try {
    const [availability, history] = await Promise.all([
      api(`/api/orders/${row.id}/availability`),
      api(`/api/orders/${row.id}/returns`)
    ])
    workflow.value = availability
    returnHistory.value = history
    if (!preserveState) {
      returnForm.occurred_date = today()
      returnForm.notes = ""
      returnForm.resolution = "REFUND"
      returnForm.items = mapReturnItems(row)
    } else {
      returnForm.items = mapReturnItems(row, returnForm.items, true)
    }
  } catch (error: any) {
    if (!silent) ElMessage.error(error.message)
  } finally {
    if (!silent) workflowLoading.value = false
  }
}
async function openWorkflow(row: any) {
  await loadWorkflow(row, { silent: false, preserveState: false })
}
async function refreshWorkflow(row: any, silent = true) {
  await loadWorkflow(row, { silent, preserveState: true })
}
function buildReturnDraftData() {
  const items = returnForm.items
    .filter(line => Number(line.quantity) > 0)
    .map(line => ({
      order_item_id: line.order_item_id,
      quantity: Number(line.quantity),
      restock: Boolean(line.restock)
    }))
  const totalReturnQty = items.reduce((sum, item) => sum + item.quantity, 0)
  const payload = {
    order_id: activeOrder.value.id,
    items,
    occurred_date: returnForm.occurred_date,
    resolution: returnForm.resolution,
    notes: returnForm.notes
  }
  const title = `客单退货：${activeOrder.value.order_no}（${totalReturnQty} 件）`
  return { items, payload, title }
}
async function saveReturnDraft() {
  if (!activeOrder.value || returnSaving.value) return
  const { items, payload, title } = buildReturnDraftData()
  if (!items.length) return ElMessage.warning("请填写至少一项退货数量")
  returnSaving.value = true
  try {
    if (editingReturnDraftId.value) {
      await api(`/api/drafts/${editingReturnDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({ title, payload })
      })
      ElMessage.success("退货草稿已更新")
    } else {
      await api("/api/drafts", {
        method: "POST",
        body: JSON.stringify({ entry_type: "ORDER_RETURN", title, payload })
      })
      ElMessage.success("退货已存为草稿")
    }
    editingReturnDraftId.value = null
    returnForm.notes = ""
    returnForm.items = mapReturnItems(activeOrder.value)
    await draftBar.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    returnSaving.value = false
  }
}
async function submitReturn() {
  if (!activeOrder.value || returnSaving.value) return
  const { items, payload, title } = buildReturnDraftData()
  if (!items.length) return ElMessage.warning("请填写至少一项退货数量")
  returnSaving.value = true
  try {
    if (editingReturnDraftId.value) {
      await api(`/api/drafts/${editingReturnDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({ title, payload })
      })
      await api(`/api/drafts/${editingReturnDraftId.value}/submit`, { method: "POST" })
      editingReturnDraftId.value = null
    } else {
      await api(`/api/orders/${activeOrder.value.id}/returns`, {
        method: "POST",
        body: JSON.stringify({ items, occurred_date: returnForm.occurred_date, resolution: returnForm.resolution, notes: returnForm.notes })
      })
    }
    ElMessage.success(returnForm.resolution === "REFUND" ? "退款退货已登记" : "换货退货已登记")
    await load(true)
    await draftBar.value?.reload()
    const refreshed = rows.value.find(row => row.id === activeOrder.value.id)
    if (refreshed) await loadWorkflow(refreshed, { silent: true, preserveState: false })
    activeDetailTab.value = "returns"
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    returnSaving.value = false
  }
}
function isCancelConflict(value: unknown): value is CancelConflict {
  if (!value || typeof value !== "object") return false
  const detail = value as Partial<CancelConflict>
  return Array.isArray(detail.options)
    && Array.isArray(detail.locked_planned_runs)
    && Array.isArray(detail.running_runs)
}

function cancelDispositionHint(value: CancelDisposition) {
  const hints: Record<CancelDisposition, string> = {
    cancel_runs: "取消仅服务本客单、尚未开工的计划；共享计划按剩余订单数量缩量。",
    convert_to_replenishment: "保留生产数量，转为企业主动补充成品库存。",
    keep_runs: "保留当前生产计划，只解除它与本客单的需求关联。"
  }
  return hints[value]
}

function openCancelConflict(row: any, detail: CancelConflict) {
  cancelOrder.value = row
  cancelConflict.value = detail
  cancelDisposition.value = detail.locked_planned_runs.length ? (detail.options[0]?.value || "cancel_runs") : "keep_runs"
  cancelConflictDialog.value = true
}

async function refreshOrderAfterAction(row: any) {
  await load()
  if (workflowDrawer.value && activeOrder.value?.id === row.id) {
    const refreshed = rows.value.find(x => x.id === row.id) || row
    await refreshWorkflow(refreshed, true)
  }
}

async function submitCancelDisposition() {
  if (!cancelOrder.value || !cancelConflict.value) return
  cancelSubmitting.value = true
  try {
    await api(`/api/orders/${cancelOrder.value.id}/cancel`, {
      method: "POST",
      body: JSON.stringify({ disposition: cancelDisposition.value })
    })
    cancelConflictDialog.value = false
    ElMessage.success("取消客单成功")
    await refreshOrderAfterAction(cancelOrder.value)
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    cancelSubmitting.value = false
  }
}

async function action(row: any, type: "confirm" | "ship-all" | "cancel") {
  const labels = {
    "confirm": "确认客单、预留库存并计算 ETA",
    "ship-all": "将全部剩余产品出库",
    "cancel": "取消客单"
  }
  try {
    await ElMessageBox.confirm(`确定${labels[type]}“${row.order_no}”吗？`, "客单操作", {
      type: type === "cancel" ? "warning" : "info"
    })
    await api(`/api/orders/${row.id}/${type}`, { method: "POST" })
    ElMessage.success(`${labels[type]}成功`)
    await refreshOrderAfterAction(row)
    await draftBar.value?.reload()
  } catch (error: any) {
    if (error === "cancel") return
    if (type === "cancel" && error instanceof ApiError && error.status === 409 && isCancelConflict(error.detail)) {
      openCancelConflict(row, error.detail)
      return
    }
    ElMessage.error(error.message)
  }
}
async function revertOrderToDraft(order: any) {
  if (!order || revertingDraft.value) return
  try {
    await ElMessageBox.confirm(
      `确定将客单“${order.order_no}”撤回至草稿状态吗？预留库存与未开工生产计划将自动释放。`,
      "撤回至草稿",
      { type: "warning", confirmButtonText: "确认撤回", cancelButtonText: "取消" }
    )
  } catch {
    return
  }
  revertingDraft.value = true
  try {
    await api(`/api/orders/${order.id}/revert-draft`, { method: "POST" })
    ElMessage.success("客单已撤回至草稿状态，可继续编辑")
    await refreshOrderAfterAction(order)
    await draftBar.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
    await refreshOrderAfterAction(order)
  } finally {
    revertingDraft.value = false
  }
}
async function handleDraftSync() {
  await load()
  if (workflowDrawer.value && activeOrder.value) {
    const refreshed = rows.value.find(r => r.id === activeOrder.value?.id)
    if (refreshed) await refreshWorkflow(refreshed, true)
  }
}
async function onEditDraft(draft: DraftRecord) {
  const p = draft.payload || {}
  const orderId = Number(p.order_id || draft.target_entity_id || 0)
  if (!orderId) return
  let order = rows.value.find(r => r.id === orderId)
  if (!order) {
    await load(true)
    order = rows.value.find(r => r.id === orderId)
  }
  if (!order) {
    ElMessage.warning("未找到对应客单，可能不在当前筛选范围内")
    return
  }
  if (draft.entry_type === "SALES_ORDER_CONFIRM" || draft.entry_type === "ORDER_SHIP") {
    await openWorkflow(order)
    return
  }
  if (draft.entry_type === "ORDER_RETURN") {
    await openWorkflow(order)
    activeDetailTab.value = "returns"
    editingReturnDraftId.value = draft.id
    returnForm.occurred_date = String(p.occurred_date || today())
    returnForm.resolution = String(p.resolution || "REFUND")
    returnForm.notes = String(p.notes || "")
    const itemMap = new Map(
      (Array.isArray(p.items) ? p.items : []).map((x: any) => [Number(x.order_item_id), x])
    )
    returnForm.items.forEach((line: any) => {
      const saved = itemMap.get(Number(line.order_item_id))
      if (saved) {
        line.quantity = Math.min(Number(saved.quantity || 0), Number(line.returnable_quantity || 0))
        line.restock = saved.restock !== undefined ? Boolean(saved.restock) : true
      } else {
        line.quantity = 0
      }
    })
  }
}
function openStockDocument(row: any) {
  workflowDrawer.value = false
  router.push({ path: "/lite-stock-documents/list", query: { order_id: row.id } })
}
function viewOutboundDocuments(row: any) {
  workflowDrawer.value = false
  router.push({
    path: "/lite-orders/documents",
    query: { keyword: row.order_no, scope: "PRODUCT" }
  })
}
onMounted(load)
useLiveRefresh(async () => {
  await load(true)
  if (workflowDrawer.value && activeOrder.value) {
    const refreshed = rows.value.find(r => r.id === activeOrder.value?.id)
    if (refreshed) await refreshWorkflow(refreshed, true)
  }
})
</script>

<template>
  <div class="erp-page orders-page">
    <ListToolbar
      v-model="keyword"
      placeholder="搜索客单号、客户名称或电话"
      :filter-count="activeFilterCount"
      :loading="loading"
      @search="load"
      @filter="filterDrawer = true"
      @refresh="load"
    >
      <el-button type="primary" @click="openCreate">
        <el-icon><Plus /></el-icon>新建客单
      </el-button>
    </ListToolbar>
    <DraftUndoBar
      ref="draftBar"
      :entry-types="['SALES_ORDER_CONFIRM', 'ORDER_SHIP', 'ORDER_RETURN']"
      @undone="handleDraftSync"
      @edit-draft="onEditDraft"
      @submitted="handleDraftSync"
    />
    <div class="content-card">
      <div class="card-head">
        <h3>客户订单</h3>
      </div>
      <el-table v-loading="loading" :data="rows" row-key="id" empty-text="暂无符合条件的客户订单">
        <el-table-column label="客单号" min-width="185">
          <template #default="{ row }">
            <span class="mono">{{ row.order_no }}</span>
          </template>
        </el-table-column>
        <el-table-column label="客户" min-width="170">
          <template #default="{ row }">
            <div class="sku-cell">
              <strong>{{ row.customer_name }}</strong><span>{{ row.customer_phone || '未留电话' }}</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="order_date" label="订单日期" width="115" />
        <el-table-column prop="required_date" label="要求交期" width="115" />
        <el-table-column label="预计完成" width="125">
          <template #default="{ row }">
            <div v-if="row.estimated_completion_at" class="sku-cell">
              <strong :class="row.eta_reliable ? '' : 'number-negative'">{{ formatDate(row.estimated_completion_at) }}</strong>
              <span>{{ row.eta_reliable ? '当前可承诺' : '仅机器排程参考' }}</span>
            </div><span v-else class="muted">待计算 / 待配置产能</span>
          </template>
        </el-table-column>
        <el-table-column label="产品数" width="90" align="right">
          <template #default="{ row }">
            {{ row.items.length }} 项
          </template>
        </el-table-column>
        <el-table-column label="订单金额" width="125" align="right">
          <template #default="{ row }">
            <strong>{{ money(row.total_amount) }}</strong>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="statusMap[row.status]?.type as any" size="small">
              {{ statusMap[row.status]?.label || row.status }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" min-width="220" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openWorkflow(row)">
              详情
            </el-button>
            <el-button v-if="row.status === 'DRAFT'" link type="primary" @click="openEditOrder(row)">
              编辑
            </el-button>
            <el-button v-if="row.status === 'DRAFT'" link @click="action(row, 'confirm')">
              确认
            </el-button>
            <el-button
              v-if="canRevertToDraft(row)"
              link
              type="warning"
              @click="revertOrderToDraft(row)"
            >
              撤回至草稿
            </el-button>
            <el-button
              v-if="['READY_TO_SHIP', 'PARTIALLY_SHIPPED'].includes(row.status)"
              link
              type="success"
              @click="openStockDocument(row)"
            >
              {{ row.status === 'PARTIALLY_SHIPPED' ? '继续开出库单' : '开出库单' }}
            </el-button>
            <el-button
              v-if="row.status === 'FULFILLED'"
              link
              type="primary"
              @click="viewOutboundDocuments(row)"
            >
              查看出库单
            </el-button>
            <span v-if="row.status === 'CANCELLED'" class="muted">已取消</span>
            <el-button
              v-if="['CONFIRMED', 'WAITING_MATERIALS'].includes(row.status) && canCancelOrder(row)"
              link
              type="danger"
              @click="action(row, 'cancel')"
            >
              取消
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-drawer v-model="filterDrawer" title="筛选客户订单" size="min(420px, 92vw)">
      <el-form label-position="top">
        <el-form-item label="订单状态">
          <el-select v-model="filters.status" clearable placeholder="全部状态" style="width:100%">
            <el-option v-for="(meta, key) in statusMap" :key="key" :label="meta.label" :value="key" />
          </el-select>
        </el-form-item>
        <el-form-item label="订单日期">
          <el-date-picker
            v-model="filters.dateRange"
            type="daterange"
            value-format="YYYY-MM-DD"
            start-placeholder="开始日期"
            end-placeholder="结束日期"
            range-separator="至"
            style="width: 100%"
          />
        </el-form-item>
        <div class="filter-drawer-footer">
          <el-button @click="resetFilters">
            重置
          </el-button><el-button type="primary" @click="applyFilters">
            应用筛选
          </el-button>
        </div>
      </el-form>
    </el-drawer>

    <el-drawer v-model="workflowDrawer" class="order-workspace-drawer" size="min(1040px, 98vw)">
      <template #header>
        <div class="order-workspace-header">
          <div class="order-workspace-title">
            <strong>客单工作区</strong>
            <span class="mono">{{ activeOrder?.order_no || '' }}</span>
            <el-tag
              v-if="activeOrder"
              :type="activeStatusMeta.type as any"
              size="small"
            >
              {{ activeStatusMeta.label }}
            </el-tag>
          </div>
          <div v-if="activeOrder" class="order-workspace-actions">
            <el-button
              v-if="activeOrder.status === 'DRAFT'"
              plain
              @click="openEditOrder(activeOrder)"
            >
              编辑客单
            </el-button>
            <el-button
              v-if="activeOrder.status === 'DRAFT'"
              type="primary"
              @click="action(activeOrder, 'confirm')"
            >
              确认并计算 ETA
            </el-button>
            <el-button
              v-if="canRevertToDraft(activeOrder)"
              plain
              type="warning"
              :loading="revertingDraft"
              @click="revertOrderToDraft(activeOrder)"
            >
              撤回至草稿
            </el-button>
            <el-button
              v-if="['READY_TO_SHIP', 'PARTIALLY_SHIPPED'].includes(activeOrder.status)"
              type="success"
              @click="openStockDocument(activeOrder)"
            >
              {{ activeOrder.status === 'PARTIALLY_SHIPPED' ? '继续开出库单' : '开出库单' }}
            </el-button>
            <el-button
              v-if="activeOrder.status === 'FULFILLED'"
              type="primary"
              @click="viewOutboundDocuments(activeOrder)"
            >
              查看出库单
            </el-button>
            <el-button
              v-if="canCancelOrder(activeOrder)"
              plain
              type="danger"
              @click="action(activeOrder, 'cancel')"
            >
              取消客单
            </el-button>
          </div>
        </div>
      </template>
      <div v-loading="workflowLoading" class="order-workspace-body">
        <el-tabs v-model="activeDetailTab" class="order-detail-tabs">
          <el-tab-pane name="overview">
            <template #label>
              <span class="detail-tab-label">订单概况</span>
            </template>
            <div v-if="activeOrder" class="detail-page">
              <div class="order-overview-strip">
                <div>
                  <span>当前状态</span>
                  <strong>{{ activeStatusMeta.label }}</strong>
                </div>
                <div><span>要求交期</span><strong>{{ activeOrder.required_date }}</strong></div>
                <div>
                  <span>预计完成</span>
                  <strong :class="workflow?.eta_reliable ? '' : 'number-negative'">{{ formatDate(workflow?.estimated_completion_at) }}</strong>
                </div>
                <div><span>产品数量</span><strong>{{ productQty(orderedQuantity) }}</strong></div>
                <div><span>订单金额</span><strong>{{ money(activeOrder.total_amount) }}</strong></div>
              </div>
              <div class="detail-section-head">
                <strong>客户与交付信息</strong>
              </div>
              <el-descriptions :column="2" border>
                <el-descriptions-item label="客户">
                  {{ activeOrder.customer_name }}
                </el-descriptions-item><el-descriptions-item label="联系电话">
                  {{ activeOrder.customer_phone || '-' }}
                </el-descriptions-item><el-descriptions-item label="订单日期">
                  {{ activeOrder.order_date }}
                </el-descriptions-item><el-descriptions-item label="要求交期">
                  <b>{{ activeOrder.required_date }}</b>
                </el-descriptions-item><el-descriptions-item label="送货地址" :span="2">
                  {{ activeOrder.customer_address || '-' }}
                </el-descriptions-item><el-descriptions-item label="备注" :span="2">
                  {{ activeOrder.notes || '-' }}
                </el-descriptions-item>
              </el-descriptions>
              <div class="detail-section-head">
                <strong>产品交付情况</strong>
              </div>
              <el-table :data="activeOrder.items" border>
                <el-table-column label="产品" min-width="200">
                  <template #default="{ row }">
                    <div class="sku-cell">
                      <strong>{{ row.product_name }}</strong><span>{{ row.product_sku }}</span>
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="订单数量" width="100" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.quantity) }}
                  </template>
                </el-table-column>
                <el-table-column label="累计出库" width="135" align="right">
                  <template #default="{ row }">
                    <div>{{ Number(row.shipped_quantity || 0) + Number(row.replacement_shipped_quantity || 0) }}</div>
                    <div v-if="Number(row.replacement_pending_quantity || 0) > 0" class="muted" style="font-size: 12px">
                      待补换货: {{ row.replacement_pending_quantity }}
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="已退" width="90" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.returned_quantity || 0) }}
                  </template>
                </el-table-column>
                <el-table-column label="剩余待发" width="100" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.remaining_quantity || 0) }}
                  </template>
                </el-table-column>
              </el-table>
              <div v-if="workflow" class="detail-section-head">
                <strong>当前处理建议</strong>
              </div>
              <el-alert
                v-if="workflow && !workflow.eta_reliable"
                :title="workflow.eta_note || '当前预计完成时间缺少可靠生产条件，仅供内部参考。'"
                type="warning"
                :closable="false"
                show-icon
              />
              <div v-if="workflow" class="next-action-card">
                <div class="next-action-icon">
                  <el-icon><Guide /></el-icon>
                </div>
                <div><span>下一步</span><strong>{{ workflowNextAction }}</strong></div>
                <el-button
                  text
                  type="primary"
                  @click="activeDetailTab = ['PURCHASE', 'CONFIGURE_BOM'].includes(workflow.next_action)
                    ? 'materials'
                    : 'inventory'"
                >
                  查看相关信息
                </el-button>
              </div>
            </div>
          </el-tab-pane>
          <el-tab-pane name="pricing">
            <template #label>
              <span class="detail-tab-label">产品与价格 <el-badge :value="activeOrder?.items?.length || 0" /></span>
            </template>
            <div v-if="activeOrder" class="detail-page">
              <div class="detail-section-head detail-section-head-first">
                <strong>成交明细</strong>
              </div>
              <el-table :data="activeOrder.items" border>
                <el-table-column label="产品" min-width="210">
                  <template #default="{ row }">
                    <div class="sku-cell">
                      <strong>{{ row.product_name }}</strong><span>{{ row.product_sku }}</span>
                    </div>
                  </template>
                </el-table-column><el-table-column label="数量" width="90" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.quantity) }}
                  </template>
                </el-table-column><el-table-column label="参考价" width="120" align="right">
                  <template #default="{ row }">
                    {{ money(row.reference_price) }}
                  </template>
                </el-table-column><el-table-column label="本单价格" width="125" align="right">
                  <template #default="{ row }">
                    <b>{{ money(row.unit_price) }}</b>
                  </template>
                </el-table-column><el-table-column label="折扣" width="90" align="right">
                  <template #default="{ row }">
                    <el-tag :type="row.discount_rate < 100 ? 'warning' : 'info'" size="small" effect="plain">
                      {{ row.discount_rate }}%
                    </el-tag>
                  </template>
                </el-table-column><el-table-column label="优惠" width="120" align="right">
                  <template #default="{ row }">
                    {{ money(row.discount_amount) }}
                  </template>
                </el-table-column><el-table-column label="小计" width="125" align="right">
                  <template #default="{ row }">
                    <b>{{ money(row.line_total) }}</b>
                  </template>
                </el-table-column>
              </el-table>
              <div class="order-price-total">
                <span>客单成交总额</span><strong>{{ money(activeOrder.total_amount) }}</strong>
              </div>
            </div>
          </el-tab-pane>
          <el-tab-pane name="inventory">
            <template #label>
              <span class="detail-tab-label">库存、生产与 ETA</span>
            </template>
            <div v-if="workflow" class="detail-page">
              <div class="detail-section-head detail-section-head-first">
                <strong>履约进度</strong>
              </div>
              <div class="workflow-panel">
                <div class="workflow-steps">
                  <div class="workflow-step active">
                    1 接单
                  </div><div class="workflow-step" :class="{ active: workflow.status !== 'DRAFT' }">
                    2 检查产品库存
                  </div><div
                    class="workflow-step"
                    :class="{
                      active: [
                        'WAITING_MATERIALS',
                        'READY_TO_SHIP',
                        'PARTIALLY_SHIPPED',
                        'FULFILLED',
                      ].includes(workflow.status),
                    }"
                  >
                    3 零件采购/备料
                  </div><div class="workflow-step" :class="{ active: ['READY_TO_SHIP', 'PARTIALLY_SHIPPED', 'FULFILLED'].includes(workflow.status) }">
                    4 生产并预留
                  </div><div class="workflow-step" :class="{ active: workflow.status === 'FULFILLED' }">
                    5 产品出库
                  </div>
                </div><div class="workflow-summary">
                  <el-tag :type="activeStatusMeta.type as any">
                    {{ activeStatusMeta.label }}
                  </el-tag><span>{{ workflowNextAction }}</span>
                </div>
              </div>
              <el-alert
                v-if="workflow.missing_bom.length"
                :title="`有 ${workflow.missing_bom.length} 个缺货产品未配置 BOM，暂不能自动生产。`"
                type="error"
                :closable="false"
                show-icon
              />
              <div class="detail-section-head">
                <strong>每个产品如何满足订单</strong>
              </div>
              <el-table :data="workflow.product_lines" border empty-text="暂无产品库存信息">
                <el-table-column label="产品" min-width="220">
                  <template #default="{ row }">
                    <div class="sku-cell">
                      <strong>{{ row.name }}</strong><span>{{ row.sku }}</span>
                    </div>
                  </template>
                </el-table-column><el-table-column label="订单数量" width="120" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.ordered_quantity) }}
                  </template>
                </el-table-column><el-table-column label="已出库" width="105" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.shipped_quantity) }}
                  </template>
                </el-table-column><el-table-column label="剩余" width="105" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.remaining_quantity) }}
                  </template>
                </el-table-column><el-table-column label="现有成品" width="105" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.current_stock) }}
                  </template>
                </el-table-column><el-table-column label="库存满足" width="105" align="right">
                  <template #default="{ row }">
                    <b class="number-positive">{{ productQty(row.reserved_quantity) }}</b>
                  </template>
                </el-table-column><el-table-column label="待生产" width="120" align="right">
                  <template #default="{ row }">
                    <b :class="row.production_required ? 'number-negative' : ''">{{ productQty(row.production_required) }}</b>
                  </template>
                </el-table-column><el-table-column label="预计可交" min-width="180">
                  <template #default="{ row }">
                    <div class="sku-cell">
                      <strong :class="row.eta_reliable ? '' : 'number-negative'">
                        {{ formatDate(row.estimated_completion_at) }}
                      </strong>
                      <span>
                        {{ row.eta_note || (row.eta_reliable ? '可承诺' : '暂不可承诺') }}
                      </span>
                    </div>
                  </template>
                </el-table-column>
              </el-table>
            </div>
          </el-tab-pane>
          <el-tab-pane name="materials">
            <template #label>
              <span class="detail-tab-label">原料与采购 <el-badge v-if="workflow?.material_lines?.length" :value="workflow.material_lines.length" /></span>
            </template>
            <div v-if="workflow" class="detail-page">
              <div class="detail-section-head detail-section-head-first">
                <strong>生产缺口所需原料</strong>
              </div>
              <el-alert v-if="workflow.next_action === 'PURCHASE'" title="存在零件缺口：按单采购零件应优先采购，其余零件办理常规入库后可重新检查。" type="warning" :closable="false" show-icon />
              <el-alert
                v-else-if="workflow.next_action === 'CONFIGURE_BOM'"
                title="缺货产品尚未配置 BOM，请先前往产品目录页面补充零件组成。"
                type="error"
                :closable="false"
                show-icon
              />
              <el-table :data="workflow.material_lines" border empty-text="当前无需额外生产，或暂无 BOM 零件需求">
                <el-table-column label="原料" min-width="230">
                  <template #default="{ row }">
                    <div class="sku-cell">
                      <strong>{{ row.name }}</strong><span>{{ row.sku }}</span>
                    </div>
                  </template>
                </el-table-column><el-table-column label="备料方式" width="140">
                  <template #default="{ row }">
                    <el-tag :type="row.supply_mode === 'BUY_TO_ORDER' ? 'warning' : 'info'" size="small" effect="plain">
                      {{ row.supply_mode === 'BUY_TO_ORDER' ? '按单采购' : '库存备料' }}
                    </el-tag>
                  </template>
                </el-table-column><el-table-column label="生产需求" width="120" align="right">
                  <template #default="{ row }">
                    {{ qty(row.required_quantity) }}
                  </template>
                </el-table-column><el-table-column label="当前库存" width="120" align="right">
                  <template #default="{ row }">
                    {{ qty(row.available_stock) }}
                  </template>
                </el-table-column><el-table-column label="采购缺口" width="120" align="right">
                  <template #default="{ row }">
                    <b :class="row.shortage_quantity ? 'number-negative' : 'number-positive'">{{ qty(row.shortage_quantity) }}</b>
                  </template>
                </el-table-column>
              </el-table>
            </div>
          </el-tab-pane>
          <el-tab-pane name="returns">
            <template #label>
              <span class="detail-tab-label">退货 <el-badge v-if="returnHistory.length" :value="returnHistory.length" /></span>
            </template>
            <div class="detail-page">
              <div class="detail-section-head detail-section-head-first">
                <strong>登记客户退货</strong>
              </div>
              <el-alert
                title="选择退款退货或换货，并填写本次实际退回数量。只有确认退回库存的合格品才会增加成品库存。"
                type="info"
                :closable="false"
                show-icon
              />
              <el-table :data="returnForm.items" border style="margin-top: 16px" empty-text="该订单没有可登记的产品">
                <el-table-column label="产品" min-width="220">
                  <template #default="{ row }">
                    <div class="sku-cell">
                      <strong>{{ row.product_name }}</strong><span>{{ row.product_sku }}</span>
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="累计出库" width="130" align="right">
                  <template #default="{ row }">
                    <div>{{ Number(row.shipped_quantity || 0) + Number(row.replacement_shipped_quantity || 0) }}</div>
                    <div v-if="Number(row.replacement_pending_quantity || 0) > 0" class="muted" style="font-size: 12px">
                      待补换货: {{ row.replacement_pending_quantity }}
                    </div>
                  </template>
                </el-table-column>
                <el-table-column prop="returned_quantity" label="已退" width="90" align="right" />
                <el-table-column prop="returnable_quantity" label="可退" width="90" align="right" />
                <el-table-column label="本次退货" width="145">
                  <template #default="{ row }">
                    <QuantityInput v-model="row.quantity" integer :min="0" :max="row.returnable_quantity" :disabled="!row.returnable_quantity" />
                  </template>
                </el-table-column>
                <el-table-column label="库存处理" width="145">
                  <template #default="{ row }">
                    <el-checkbox v-model="row.restock" :disabled="!row.returnable_quantity">
                      合格品回库
                    </el-checkbox>
                  </template>
                </el-table-column>
              </el-table>
              <div class="return-form-footer">
                <el-select v-model="returnForm.resolution" style="width: 100%">
                  <el-option label="退款退货" value="REFUND" />
                  <el-option label="换货退货" value="REPLACE" />
                </el-select>
                <el-date-picker v-model="returnForm.occurred_date" type="date" value-format="YYYY-MM-DD" placeholder="退货日期" style="width: 100%" />
                <el-input v-model="returnForm.notes" placeholder="退货原因或备注" clearable />
                <div class="return-form-actions">
                  <el-button :loading="returnSaving" @click="saveReturnDraft">
                    存为草稿
                  </el-button>
                  <el-button type="primary" :loading="returnSaving" @click="submitReturn">
                    登记退货
                  </el-button>
                </div>
              </div>
              <div class="detail-section-head">
                <strong>退货记录</strong>
              </div>
              <el-table :data="returnHistory" border empty-text="暂无退货记录">
                <el-table-column prop="return_no" label="退货单号" min-width="185" />
                <el-table-column label="产品" min-width="190">
                  <template #default="{ row }">
                    {{ row.product_name }} · {{ row.product_sku }}
                  </template>
                </el-table-column>
                <el-table-column label="数量" width="110" align="right">
                  <template #default="{ row }">
                    {{ productQty(row.quantity) }} {{ row.unit }}
                  </template>
                </el-table-column>
                <el-table-column label="类型" width="100">
                  <template #default="{ row }">
                    <el-tag :type="row.resolution === 'REFUND' ? 'warning' : 'primary'" size="small">
                      {{ row.resolution === 'REFUND' ? '退款' : '换货' }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="库存处理" width="120">
                  <template #default="{ row }">
                    <el-tag :type="row.restocked ? 'success' : 'info'" size="small">
                      {{ row.restocked ? '已入库' : '不入库' }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="退款金额 / 换货" min-width="180">
                  <template #default="{ row }">
                    <span v-if="row.resolution === 'REPLACE'">换货补发</span>
                    <span v-else-if="row.refund_unit_price_snapshot == null">—</span>
                    <span v-else>{{ money(row.refund_unit_price_snapshot) }} / 件，合计 {{ money(row.refund_total) }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="日期" width="120">
                  <template #default="{ row }">
                    {{ formatDate(row.occurred_at) }}
                  </template>
                </el-table-column>
              </el-table>
            </div>
          </el-tab-pane>
        </el-tabs>
      </div>
    </el-drawer>

    <el-dialog
      v-model="cancelConflictDialog"
      title="取消客单前处理生产计划"
      width="min(560px, 92vw)"
      :close-on-click-modal="!cancelSubmitting"
      destroy-on-close
    >
      <el-alert
        :title="cancelConflict?.message || '该客单存在关联生产计划，请先选择处置方式。'"
        type="warning"
        :closable="false"
        show-icon
      />
      <div v-if="cancelConflict" class="cancel-plan-summary">
        <div v-if="cancelConflict.locked_planned_runs.length" class="cancel-run-group">
          <span>已排定未开工</span>
          <el-tag v-for="run in cancelConflict.locked_planned_runs" :key="run.id" type="warning" effect="plain">
            {{ run.run_no }} · {{ productQty(run.planned_quantity) }}
          </el-tag>
        </div>
        <div v-if="cancelConflict.running_runs.length" class="cancel-run-group">
          <span>正在生产</span>
          <el-tag v-for="run in cancelConflict.running_runs" :key="run.id" type="primary" effect="light">
            {{ run.run_no }} · {{ productQty(run.planned_quantity) }}
          </el-tag>
        </div>
        <el-alert
          v-if="cancelConflict.running_runs.length"
          title="正在生产的计划不会被强制停止；取消客单后只解除订单关联。"
          type="info"
          :closable="false"
          show-icon
        />
      </div>
      <div v-if="cancelConflict?.locked_planned_runs.length" class="cancel-disposition-section">
        <div class="cancel-disposition-title">
          请选择未开工计划的处理方式
        </div>
        <el-radio-group v-model="cancelDisposition" class="cancel-disposition-list">
          <el-radio
            v-for="option in cancelConflict.options"
            :key="option.value"
            :value="option.value"
            border
            class="cancel-disposition-option"
          >
            <span class="cancel-option-copy">
              <strong>{{ option.label }}</strong>
              <small>{{ cancelDispositionHint(option.value) }}</small>
            </span>
          </el-radio>
        </el-radio-group>
      </div>
      <template #footer>
        <el-button :disabled="cancelSubmitting" @click="cancelConflictDialog = false">
          暂不取消
        </el-button>
        <el-button type="danger" :loading="cancelSubmitting" @click="submitCancelDisposition">
          确认取消客单
        </el-button>
      </template>
    </el-dialog>

    <el-drawer v-model="drawer" :title="editingOrderId ? '编辑草稿客单' : '新建客户订单'" size="min(760px, 96vw)">
      <el-form label-position="top">
        <div class="form-grid">
          <el-form-item label="客户名称" required>
            <el-input v-model="form.customer_name" placeholder="公司或联系人名称" />
          </el-form-item>
          <el-form-item label="联系电话">
            <el-input v-model="form.customer_phone" placeholder="手机或座机" />
          </el-form-item>
          <el-form-item label="订单日期">
            <el-date-picker v-model="form.order_date" type="date" value-format="YYYY-MM-DD" style="width:100%" />
          </el-form-item>
          <el-form-item label="要求交期" required>
            <el-date-picker v-model="form.required_date" type="date" value-format="YYYY-MM-DD" :disabled-date="disableRequiredDate" style="width:100%" />
          </el-form-item>
          <el-form-item label="送货地址">
            <el-input v-model="form.customer_address" />
          </el-form-item>
          <el-form-item class="span-2" label="备注">
            <el-input v-model="form.notes" type="textarea" :rows="2" />
          </el-form-item>
        </div>
        <div class="section-label">
          <span>产品明细</span><el-button size="small" plain @click="addLine">
            <el-icon><Plus /></el-icon>添加产品
          </el-button>
        </div>
        <el-table :data="form.items" border>
          <el-table-column label="产品" min-width="260">
            <template #default="{ row: line }">
              <el-select v-model="line.product_id" filterable placeholder="选择产品" style="width:100%" @change="productChanged(line)">
                <el-option
                  v-for="product in products"
                  :key="product.id"
                  :label="`${product.sku} · ${product.name}（库存 ${productQty(product.stock_qty)}）`"
                  :value="product.id"
                  :disabled="form.items.some(x => x !== line && x.product_id === product.id)"
                />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="数量" width="125">
            <template #default="{ row: line }">
              <QuantityInput v-model="line.quantity" integer :min="1" />
            </template>
          </el-table-column>
          <el-table-column label="参考价" width="105" align="right">
            <template #default="{ row: line }">
              {{ money(line.reference_price || 0) }}
            </template>
          </el-table-column>
          <el-table-column label="本单价格" width="135">
            <template #default="{ row: line }">
              <el-input-number v-model="line.unit_price" :min="0" :precision="2" :controls="false" style="width:100%" />
            </template>
          </el-table-column>
          <el-table-column label="折扣" width="80" align="right">
            <template #default="{ row: line }">
              {{ line.reference_price ? Math.round(line.unit_price / line.reference_price * 100) : 100 }}%
            </template>
          </el-table-column>
          <el-table-column label="小计" width="105" align="right">
            <template #default="{ row: line }">
              {{ money(line.quantity * line.unit_price) }}
            </template>
          </el-table-column>
          <el-table-column width="58">
            <template #default="{ $index }">
              <el-button link type="danger" @click="form.items.splice($index, 1)">
                <el-icon><Delete /></el-icon>
              </el-button>
            </template>
          </el-table-column>
        </el-table>
        <div class="line-total">
          订单合计 <strong>{{ money(total) }}</strong>
        </div>
        <div class="drawer-footer">
          <el-button @click="drawer = false">
            取消
          </el-button><el-button type="primary" :loading="saving" @click="save">
            {{ editingOrderId ? '保存修改' : '保存为草稿' }}
          </el-button>
        </div>
      </el-form>
    </el-drawer>
  </div>
</template>

<style scoped>
.cancel-plan-summary {
  display: grid;
  gap: 12px;
  margin: 16px 0;
}

.cancel-run-group {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.cancel-run-group > span {
  width: 104px;
  color: var(--el-text-color-secondary);
}

.cancel-disposition-section {
  margin-top: 16px;
}

.cancel-disposition-title {
  margin-bottom: 10px;
  color: var(--el-text-color-regular);
  font-weight: 600;
}

.cancel-disposition-list {
  display: grid;
  gap: 10px;
  width: 100%;
}

.cancel-disposition-option {
  width: 100%;
  height: auto;
  min-height: 66px;
  margin: 0;
  padding: 12px 16px;
  white-space: normal;
}

.cancel-option-copy {
  display: grid;
  gap: 4px;
  line-height: 1.45;
}

.cancel-option-copy small {
  color: var(--el-text-color-secondary);
}
.return-form-footer {
  display: grid;
  grid-template-columns: 150px 150px minmax(180px, 1fr) auto;
  gap: 12px;
  align-items: center;
  margin-top: 16px;
}

.return-form-actions {
  display: flex;
  gap: 8px;
}

@media (max-width: 760px) {
  .return-form-footer {
    grid-template-columns: 1fr;
  }
}
</style>
