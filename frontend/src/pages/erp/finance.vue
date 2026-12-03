<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus"
import { onMounted, ref, computed, reactive } from "vue"
import { useUserStore } from "@/pinia/stores/user"
import { api, formatTime, useLiveRefresh } from "./api"
import DraftUndoBar, { type DraftRecord } from "./components/DraftUndoBar.vue"
import ListToolbar from "./components/ListToolbar.vue"

interface Receivable {
  id: number
  receivable_no: string
  order_id: number
  order_no: string
  customer_name: string
  amount: number
  settled_amount: number
  remaining_amount: number
  credit_offset_amount: number
  status: string
  created_at: string
  related_stock_transaction_id: number | null
}

interface Payment {
  id: number
  payment_no: string
  customer_name: string
  amount: number
  allocated_amount: number
  payment_date: string
  method: string
  notes: string
  created_at: string
}

interface CustomerCredit {
  id: number
  credit_no: string
  order_id: number | null
  order_return_id: number | null
  receivable_id: number | null
  customer_name: string
  amount: number
  settled_amount: number
  remaining_amount: number
  kind: string
  status: string
  notes: string
  created_at: string
}

const userStore = useUserStore()
const isAdmin = computed(() => userStore.roles.includes("ADMIN"))
const draftBar = ref<InstanceType<typeof DraftUndoBar> | null>(null)
const today = () => new Date().toISOString().slice(0, 10)
const round2 = (val: number) => Math.round((Number(val) || 0) * 100) / 100

const loading = ref(false)
const tab = ref("receivables")
const keyword = ref("")
const receivableRows = ref<Receivable[]>([])
const paymentRows = ref<Payment[]>([])
const creditRows = ref<CustomerCredit[]>([])
const paymentDialog = ref(false)
const allocateDialog = ref(false)
const settleDialog = ref(false)
const savingPayment = ref(false)
const savingAllocate = ref(false)
const savingSettle = ref(false)
const editingPaymentDraftId = ref<number | null>(null)
const editingAllocateDraftId = ref<number | null>(null)
const paymentForm = reactive({ customer_name: "", amount: 0, payment_date: today(), method: "TRANSFER", notes: "" })
const allocateForm = reactive<{ payment_id: number, receivable_id: number | undefined, amount: number }>({ payment_id: 0, receivable_id: undefined, amount: 0 })
const settleForm = reactive({ credit_id: 0, settled_amount: 0, notes: "" })
const availableReceivables = ref<Receivable[]>([])

const statusLabels: Record<string, string> = { OPEN: "待收款", PARTIAL: "部分收款", SETTLED: "已结清", CANCELLED: "已取消" }
const creditStatusLabels: Record<string, string> = { OPEN: "待退款", PARTIAL: "部分退款", SETTLED: "已结清" }
const statusTypes: Record<string, string> = { OPEN: "primary", PARTIAL: "warning", SETTLED: "success", CANCELLED: "info" }
const methodLabels: Record<string, string> = { TRANSFER: "银行转账", CASH: "现金", OTHER: "其他" }
const kindLabels: Record<string, string> = { OFFSET_RECEIVABLE: "退货冲减应收", REFUND_DUE: "应退款给客户" }

const rows = computed<(Receivable | Payment | CustomerCredit)[]>(() => {
  if (tab.value === "receivables") return receivableRows.value
  if (tab.value === "credits") return creditRows.value
  return paymentRows.value
})

const filteredRows = computed(() => {
  const token = keyword.value.trim().toLowerCase()
  return rows.value.filter((row) => {
    if (!token) return true
    if (tab.value === "receivables") {
      const r = row as Receivable
      return `${r.receivable_no} ${r.order_no} ${r.customer_name}`.toLowerCase().includes(token)
    }
    if (tab.value === "credits") {
      const c = row as CustomerCredit
      return `${c.credit_no} ${c.customer_name}`.toLowerCase().includes(token)
    }
    const p = row as Payment
    return `${p.payment_no} ${p.customer_name}`.toLowerCase().includes(token)
  })
})

const openReceivables = computed(() => receivableRows.value.filter(r => r.status !== "CANCELLED"))
const totalReceivable = computed(() => openReceivables.value.reduce((s, r) => s + (r.remaining_amount ?? (r.amount - (r.settled_amount || 0))), 0))
const totalSettled = computed(() => openReceivables.value.reduce((s, r) => s + (r.settled_amount || 0), 0))
const totalCreditDue = computed(() => creditRows.value.filter(c => c.status === "OPEN").reduce((s, c) => s + (c.amount - (c.settled_amount || 0)), 0))

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    const [receivables, payments, credits] = await Promise.all([
      api<Receivable[]>("/api/finance/receivables"),
      api<Payment[]>("/api/finance/payments"),
      api<CustomerCredit[]>("/api/finance/credits")
    ])
    receivableRows.value = receivables
    paymentRows.value = payments
    creditRows.value = credits
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    if (!silent) loading.value = false
  }
}

function openNewPaymentDialog() {
  editingPaymentDraftId.value = null
  paymentForm.customer_name = ""
  paymentForm.amount = 0
  paymentForm.payment_date = today()
  paymentForm.method = "TRANSFER"
  paymentForm.notes = ""
  paymentDialog.value = true
}

function validatePaymentForm() {
  if (!paymentForm.customer_name.trim()) {
    ElMessage.warning("请输入客户名称")
    return false
  }
  if (!paymentForm.amount || Number(paymentForm.amount) <= 0) {
    ElMessage.warning("请输入大于 0 的收款金额")
    return false
  }
  if (!paymentForm.payment_date) {
    ElMessage.warning("请选择收款日期")
    return false
  }
  return true
}

function buildPaymentDraftData() {
  const payload = {
    customer_name: paymentForm.customer_name.trim(),
    amount: round2(paymentForm.amount),
    payment_date: paymentForm.payment_date,
    method: paymentForm.method,
    notes: paymentForm.notes
  }
  const title = `收款：${payload.customer_name}（${payload.amount.toFixed(2)}）`
  return { title, payload }
}

async function savePaymentDraft() {
  if (savingPayment.value || !validatePaymentForm()) return
  savingPayment.value = true
  const { title, payload } = buildPaymentDraftData()
  try {
    if (editingPaymentDraftId.value) {
      await api(`/api/drafts/${editingPaymentDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({ title, payload })
      })
      ElMessage.success("收款草稿已更新")
    } else {
      await api("/api/drafts", {
        method: "POST",
        body: JSON.stringify({ entry_type: "PAYMENT", title, payload })
      })
      ElMessage.success("收款已存为草稿")
    }
    editingPaymentDraftId.value = null
    paymentDialog.value = false
    await draftBar.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    savingPayment.value = false
  }
}

async function createPayment() {
  if (savingPayment.value || !validatePaymentForm()) return
  savingPayment.value = true
  const { title, payload } = buildPaymentDraftData()
  try {
    if (editingPaymentDraftId.value) {
      await api(`/api/drafts/${editingPaymentDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({ title, payload })
      })
      await api(`/api/drafts/${editingPaymentDraftId.value}/submit`, { method: "POST" })
      editingPaymentDraftId.value = null
    } else {
      await api("/api/finance/payments", {
        method: "POST",
        body: JSON.stringify(payload)
      })
    }
    ElMessage.success("收款记录已创建")
    paymentDialog.value = false
    await load()
    await draftBar.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    savingPayment.value = false
  }
}

async function openAllocateDialog(payment: Payment) {
  editingAllocateDraftId.value = null
  try {
    const receivables = await api<Receivable[]>("/api/finance/receivables")
    availableReceivables.value = receivables.filter(
      (r: Receivable) => (r.status === "OPEN" || r.status === "PARTIAL") && r.customer_name === payment.customer_name
    )
    allocateForm.payment_id = payment.id
    allocateForm.receivable_id = undefined
    allocateForm.amount = round2(payment.amount - (payment.allocated_amount || 0))
    allocateDialog.value = true
  } catch (error: any) {
    ElMessage.error(error.message)
  }
}

function onAllocateReceivableChange() {
  const payment = paymentRows.value.find(p => p.id === allocateForm.payment_id)
  const receivable = availableReceivables.value.find(r => r.id === allocateForm.receivable_id)
  if (!payment || !receivable) return
  const paymentRemaining = payment.amount - (payment.allocated_amount || 0)
  const receivableRemaining = receivable.remaining_amount ?? (receivable.amount - (receivable.settled_amount || 0))
  allocateForm.amount = round2(Math.min(paymentRemaining, receivableRemaining))
}

function validateAllocateForm() {
  if (!allocateForm.receivable_id || allocateForm.receivable_id <= 0) {
    ElMessage.warning("请选择待收款订单")
    return false
  }
  if (!allocateForm.amount || Number(allocateForm.amount) <= 0) {
    ElMessage.warning("请输入大于 0 的冲抵金额")
    return false
  }
  return true
}

function buildAllocateDraftData() {
  const receivableId = Number(allocateForm.receivable_id)
  const amount = round2(allocateForm.amount)
  const receivable = availableReceivables.value.find(r => r.id === receivableId)
  const payload = { payment_id: allocateForm.payment_id, receivable_id: receivableId, amount }
  const title = `收款冲抵：${receivable ? receivable.order_no : `#${receivableId}`}（${amount.toFixed(2)}）`
  return { title, payload }
}

async function saveAllocateDraft() {
  if (savingAllocate.value || !validateAllocateForm()) return
  savingAllocate.value = true
  const { title, payload } = buildAllocateDraftData()
  try {
    if (editingAllocateDraftId.value) {
      await api(`/api/drafts/${editingAllocateDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({ title, payload })
      })
      ElMessage.success("冲抵草稿已更新")
    } else {
      await api("/api/drafts", {
        method: "POST",
        body: JSON.stringify({ entry_type: "PAYMENT_ALLOCATE", title, payload })
      })
      ElMessage.success("冲抵已存为草稿")
    }
    editingAllocateDraftId.value = null
    allocateDialog.value = false
    await draftBar.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    savingAllocate.value = false
  }
}

async function allocatePayment() {
  if (savingAllocate.value || !validateAllocateForm()) return
  savingAllocate.value = true
  const { title, payload } = buildAllocateDraftData()
  try {
    if (editingAllocateDraftId.value) {
      await api(`/api/drafts/${editingAllocateDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({ title, payload })
      })
      await api(`/api/drafts/${editingAllocateDraftId.value}/submit`, { method: "POST" })
      editingAllocateDraftId.value = null
    } else {
      await api(`/api/finance/payments/${payload.payment_id}/allocate`, {
        method: "POST",
        body: JSON.stringify({ receivable_id: payload.receivable_id, amount: payload.amount })
      })
    }
    ElMessage.success("收款已用于冲抵应收")
    allocateDialog.value = false
    await load()
    await draftBar.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    savingAllocate.value = false
  }
}

async function openSettleDialog(credit: CustomerCredit) {
  settleForm.credit_id = credit.id
  settleForm.settled_amount = round2(credit.amount - (credit.settled_amount || 0))
  settleForm.notes = ""
  settleDialog.value = true
}

async function settleCredit() {
  if (savingSettle.value) return
  if (!settleForm.settled_amount || Number(settleForm.settled_amount) <= 0) {
    ElMessage.warning("请输入大于 0 的退款金额")
    return
  }
  savingSettle.value = true
  try {
    await api(`/api/finance/credits/${settleForm.credit_id}/settle`, {
      method: "POST",
      body: JSON.stringify({ settled_amount: round2(settleForm.settled_amount), notes: settleForm.notes })
    })
    ElMessage.success("退款登记完成")
    settleDialog.value = false
    await load()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    savingSettle.value = false
  }
}

async function onEditDraft(draft: DraftRecord) {
  const p = draft.payload || {}
  if (draft.entry_type === "PAYMENT") {
    editingPaymentDraftId.value = draft.id
    paymentForm.customer_name = String(p.customer_name || "")
    paymentForm.amount = round2(Number(p.amount || 0))
    paymentForm.payment_date = String(p.payment_date || today())
    paymentForm.method = String(p.method || "TRANSFER")
    paymentForm.notes = String(p.notes || "")
    paymentDialog.value = true
    return
  }
  if (draft.entry_type === "PAYMENT_ALLOCATE") {
    try {
      if (!paymentRows.value.length) await load()
      const paymentId = Number(p.payment_id || 0)
      const payment = paymentRows.value.find(item => item.id === paymentId)
      const receivables = await api<Receivable[]>("/api/finance/receivables")
      availableReceivables.value = receivables.filter(
        (r: Receivable) => (r.status === "OPEN" || r.status === "PARTIAL") && (!payment || r.customer_name === payment.customer_name)
      )
      editingAllocateDraftId.value = draft.id
      allocateForm.payment_id = paymentId
      allocateForm.receivable_id = p.receivable_id ? Number(p.receivable_id) : undefined
      allocateForm.amount = round2(Number(p.amount || 0))
      allocateDialog.value = true
    } catch (error: any) {
      ElMessage.error(error.message)
    }
  }
}

onMounted(load)
useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <DraftUndoBar
      ref="draftBar"
      :entry-types="['PAYMENT', 'PAYMENT_ALLOCATE']"
      @undone="load()"
      @edit-draft="onEditDraft"
      @submitted="load()"
    />
    <div class="metric-grid" style="grid-template-columns:repeat(3,minmax(0,1fr))">
      <div class="metric-card">
        <div>
          <div class="metric-label">客户未收</div>
          <div class="metric-value">{{ totalReceivable.toFixed(2) }}</div>
          <div class="metric-note">仍需向客户收取</div>
        </div>
        <div class="metric-icon"><el-icon><Coin /></el-icon></div>
      </div>
      <div class="metric-card">
        <div>
          <div class="metric-label">客户已收</div>
          <div class="metric-value">{{ totalSettled.toFixed(2) }}</div>
          <div class="metric-note">已用于订单应收</div>
        </div>
        <div class="metric-icon"><el-icon><Wallet /></el-icon></div>
      </div>
      <div class="metric-card">
        <div>
          <div class="metric-label">退款 / 贷项</div>
          <div class="metric-value">{{ totalCreditDue.toFixed(2) }}</div>
          <div class="metric-note">仍需退款或冲减</div>
        </div>
        <div class="metric-icon"><el-icon><RefreshLeft /></el-icon></div>
      </div>
    </div>

    <el-tabs v-model="tab" @tab-change="() => load()">
      <el-tab-pane label="应收" name="receivables" />
      <el-tab-pane label="收款" name="payments" />
      <el-tab-pane label="退款与贷项" name="credits" />
    </el-tabs>

    <ListToolbar v-model="keyword" :placeholder="tab === 'receivables' ? '搜索订单或客户' : tab === 'credits' ? '搜索退款客户' : '搜索收款客户'" :loading="loading" @refresh="load">
      <el-button v-if="tab === 'payments'" type="primary" @click="openNewPaymentDialog">
        <el-icon><Plus /></el-icon>新建收款
      </el-button>
    </ListToolbar>

    <div class="content-card">
      <el-table v-loading="loading" :data="filteredRows" row-key="id" empty-text="暂无数据">
        <template v-if="tab === 'receivables'">
          <el-table-column label="客户" prop="customer_name" min-width="120" />
          <el-table-column label="订单" prop="order_no" width="150" />
          <el-table-column label="应收金额" prop="amount" width="120" align="right" />
          <el-table-column label="已收" prop="settled_amount" width="120" align="right" />
          <el-table-column label="退货冲减" width="120" align="right">
            <template #default="{ row }">{{ (row.credit_offset_amount || 0).toFixed(2) }}</template>
          </el-table-column>
          <el-table-column label="未收" width="120" align="right">
            <template #default="{ row }">{{ (row.remaining_amount ?? (row.amount - row.settled_amount)).toFixed(2) }}</template>
          </el-table-column>
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <el-tag :type="(statusTypes[row.status] as any) || 'info'" size="small">{{ statusLabels[row.status] || row.status }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="创建时间" width="170">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
        </template>
        <template v-else-if="tab === 'credits'">
          <el-table-column label="客户" prop="customer_name" min-width="120" />
          <el-table-column label="处理方式" min-width="150">
            <template #default="{ row }">{{ kindLabels[row.kind] || row.kind }}</template>
          </el-table-column>
          <el-table-column label="金额" prop="amount" width="120" align="right" />
          <el-table-column label="已退款/冲减" prop="settled_amount" width="130" align="right" />
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <el-tag :type="(statusTypes[row.status] as any) || 'info'" size="small">{{ creditStatusLabels[row.status] || statusLabels[row.status] || row.status }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="创建时间" width="170">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="100" fixed="right">
            <template #default="{ row }">
              <el-button v-if="row.status === 'OPEN' && isAdmin" link type="primary" @click="openSettleDialog(row as any)">登记退款</el-button>
            </template>
          </el-table-column>
        </template>
        <template v-else>
          <el-table-column label="客户" prop="customer_name" min-width="120" />
          <el-table-column label="收款金额" prop="amount" width="120" align="right" />
          <el-table-column label="已用于应收" prop="allocated_amount" width="120" align="right" />
          <el-table-column label="收款方式" width="100">
            <template #default="{ row }">{{ methodLabels[row.method] || row.method }}</template>
          </el-table-column>
          <el-table-column label="收款日期" prop="payment_date" width="120" />
          <el-table-column label="操作" width="100" fixed="right">
            <template #default="{ row }">
              <el-button v-if="row.allocated_amount < row.amount" link type="primary" @click="openAllocateDialog(row as any)">冲抵应收</el-button>
            </template>
          </el-table-column>
        </template>
      </el-table>
    </div>

    <el-dialog v-model="paymentDialog" :title="editingPaymentDraftId ? '编辑收款草稿' : '新建收款'" width="480px" :close-on-click-modal="!savingPayment">
      <el-form label-position="top">
        <el-form-item label="客户名称" required><el-input v-model="paymentForm.customer_name" /></el-form-item>
        <el-form-item label="收款金额" required><el-input-number v-model="paymentForm.amount" :min="0" :precision="2" style="width:100%" /></el-form-item>
        <el-form-item label="收款日期" required><el-date-picker v-model="paymentForm.payment_date" type="date" value-format="YYYY-MM-DD" style="width:100%" /></el-form-item>
        <el-form-item label="收款方式">
          <el-select v-model="paymentForm.method" style="width:100%">
            <el-option label="银行转账" value="TRANSFER" />
            <el-option label="现金" value="CASH" />
            <el-option label="其他" value="OTHER" />
          </el-select>
        </el-form-item>
        <el-form-item label="备注"><el-input v-model="paymentForm.notes" type="textarea" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="savingPayment" @click="paymentDialog = false">取消</el-button>
        <el-button :loading="savingPayment" @click="savePaymentDraft">存为草稿</el-button>
        <el-button type="primary" :loading="savingPayment" @click="createPayment">确认</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="allocateDialog" :title="editingAllocateDraftId ? '编辑冲抵草稿' : '用收款冲抵应收'" width="480px" :close-on-click-modal="!savingAllocate">
      <el-form label-position="top">
        <el-form-item label="选择客户订单应收" required>
          <el-select v-model="allocateForm.receivable_id" style="width:100%" placeholder="选择待收款订单" @change="onAllocateReceivableChange">
            <el-option v-for="r in availableReceivables" :key="r.id" :label="`${r.order_no} - ${r.customer_name}（未收 ${(r.remaining_amount ?? (r.amount - r.settled_amount)).toFixed(2)}）`" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="本次冲抵金额" required><el-input-number v-model="allocateForm.amount" :min="0" :precision="2" style="width:100%" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="savingAllocate" @click="allocateDialog = false">取消</el-button>
        <el-button :loading="savingAllocate" @click="saveAllocateDraft">存为草稿</el-button>
        <el-button type="primary" :loading="savingAllocate" @click="allocatePayment">确认冲抵</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="settleDialog" title="登记客户退款" width="480px" :close-on-click-modal="!savingSettle">
      <el-form label-position="top">
        <el-form-item label="退款金额" required><el-input-number v-model="settleForm.settled_amount" :min="0" :precision="2" style="width:100%" /></el-form-item>
        <el-form-item label="备注"><el-input v-model="settleForm.notes" type="textarea" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="savingSettle" @click="settleDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingSettle" @click="settleCredit">确认登记</el-button>
      </template>
    </el-dialog>
  </div>
</template>
