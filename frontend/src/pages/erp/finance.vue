<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"
import { useUserStore } from "@/pinia/stores/user"
import { api, formatTime, useLiveRefresh } from "./api"
import DraftUndoBar, { type DraftRecord } from "./components/DraftUndoBar.vue"
import ListToolbar from "./components/ListToolbar.vue"
import { round2, submitDraftOrApi, today, upsertDraft } from "./composables/useErp"

interface Receivable { id: number; receivable_no: string; order_id: number; order_no: string; customer_name: string; amount: number; settled_amount: number; remaining_amount: number; credit_offset_amount: number; status: string; created_at: string; related_stock_transaction_id: number | null }
interface Payment { id: number; payment_no: string; customer_name: string; amount: number; allocated_amount: number; payment_date: string; method: string; notes: string; created_at: string }
interface CustomerCredit { id: number; credit_no: string; order_id: number | null; order_return_id: number | null; receivable_id: number | null; customer_name: string; amount: number; settled_amount: number; remaining_amount: number; kind: string; status: string; notes: string; created_at: string }

const isAdmin = computed(() => useUserStore().roles.includes("ADMIN"))
const draftBar = ref<InstanceType<typeof DraftUndoBar> | null>(null)
const loading = ref(false), tab = ref("receivables"), keyword = ref("")
const receivableRows = ref<Receivable[]>([]), paymentRows = ref<Payment[]>([]), creditRows = ref<CustomerCredit[]>([]), availableReceivables = ref<Receivable[]>([])
const paymentDialog = ref(false), allocateDialog = ref(false), settleDialog = ref(false), savingPayment = ref(false), savingAllocate = ref(false), savingSettle = ref(false)
const editingPaymentDraftId = ref<number | null>(null), editingAllocateDraftId = ref<number | null>(null)
const paymentForm = reactive({ customer_name: "", amount: 0, payment_date: today(), method: "TRANSFER", notes: "" })
const allocateForm = reactive<{ payment_id: number; receivable_id: number | undefined; amount: number }>({ payment_id: 0, receivable_id: undefined, amount: 0 })
const settleForm = reactive({ credit_id: 0, settled_amount: 0, notes: "" })

const statusLabels: Record<string, string> = { OPEN: "待收款", PARTIAL: "部分收款", SETTLED: "已结清", CANCELLED: "已取消" }
const creditStatusLabels: Record<string, string> = { OPEN: "待退款", PARTIAL: "部分退款", SETTLED: "已结清" }
const statusTypes: Record<string, string> = { OPEN: "primary", PARTIAL: "warning", SETTLED: "success", CANCELLED: "info" }
const methodLabels: Record<string, string> = { TRANSFER: "银行转账", CASH: "现金", OTHER: "其他" }
const kindLabels: Record<string, string> = { OFFSET_RECEIVABLE: "退货冲减应收", REFUND_DUE: "应退款给客户" }

const filteredRows = computed<(Receivable | Payment | CustomerCredit)[]>(() => {
  const list = tab.value === "receivables" ? receivableRows.value : tab.value === "credits" ? creditRows.value : paymentRows.value
  const k = keyword.value.trim().toLowerCase()
  return !k ? list : list.filter((r: any) => `${r.receivable_no || ""} ${r.order_no || ""} ${r.credit_no || ""} ${r.payment_no || ""} ${r.customer_name}`.toLowerCase().includes(k))
})
const openReceivables = computed(() => receivableRows.value.filter(r => r.status !== "CANCELLED"))
const totalReceivable = computed(() => openReceivables.value.reduce((s, r) => s + (r.remaining_amount ?? (r.amount - (r.settled_amount || 0))), 0))
const totalSettled = computed(() => openReceivables.value.reduce((s, r) => s + (r.settled_amount || 0), 0))
const totalCreditDue = computed(() => creditRows.value.filter(c => c.status === "OPEN").reduce((s, c) => s + (c.amount - (c.settled_amount || 0)), 0))

async function load(silent = false) {
  if (!silent) loading.value = true
  try { [receivableRows.value, paymentRows.value, creditRows.value] = await Promise.all([api<Receivable[]>("/api/finance/receivables"), api<Payment[]>("/api/finance/payments"), api<CustomerCredit[]>("/api/finance/credits")]) }
  catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
const openNewPaymentDialog = () => { editingPaymentDraftId.value = null; Object.assign(paymentForm, { customer_name: "", amount: 0, payment_date: today(), method: "TRANSFER", notes: "" }); paymentDialog.value = true }
function buildPaymentDraft() {
  if (!paymentForm.customer_name.trim()) return ElMessage.warning("请输入客户名称"), null
  if (!paymentForm.amount || Number(paymentForm.amount) <= 0) return ElMessage.warning("请输入大于 0 的收款金额"), null
  if (!paymentForm.payment_date) return ElMessage.warning("请选择收款日期"), null
  const payload = { customer_name: paymentForm.customer_name.trim(), amount: round2(paymentForm.amount), payment_date: paymentForm.payment_date, method: paymentForm.method, notes: paymentForm.notes }
  return { title: `收款：${payload.customer_name}（${payload.amount.toFixed(2)}）`, payload }
}
async function handlePaymentAction(asDraft: boolean) {
  if (savingPayment.value) return
  const d = buildPaymentDraft(); if (!d) return
  savingPayment.value = true
  try {
    if (asDraft) { await upsertDraft(editingPaymentDraftId.value, "PAYMENT", d.title, d.payload); ElMessage.success(editingPaymentDraftId.value ? "收款草稿已更新" : "收款已存为草稿") }
    else { await submitDraftOrApi(editingPaymentDraftId.value, d.title, d.payload, "/api/finance/payments"); ElMessage.success("收款记录已创建"); await load() }
    editingPaymentDraftId.value = null; paymentDialog.value = false; await draftBar.value?.reload()
  } catch (e: any) { ElMessage.error(e.message) } finally { savingPayment.value = false }
}
async function openAllocateDialog(payment: Payment) {
  editingAllocateDraftId.value = null
  try {
    availableReceivables.value = (await api<Receivable[]>("/api/finance/receivables")).filter(r => (r.status === "OPEN" || r.status === "PARTIAL") && r.customer_name === payment.customer_name)
    Object.assign(allocateForm, { payment_id: payment.id, receivable_id: undefined, amount: round2(payment.amount - (payment.allocated_amount || 0)) })
    allocateDialog.value = true
  } catch (e: any) { ElMessage.error(e.message) }
}
function onAllocateReceivableChange() {
  const p = paymentRows.value.find(x => x.id === allocateForm.payment_id), r = availableReceivables.value.find(x => x.id === allocateForm.receivable_id)
  if (p && r) allocateForm.amount = round2(Math.min(p.amount - (p.allocated_amount || 0), r.remaining_amount ?? (r.amount - (r.settled_amount || 0))))
}
function buildAllocateDraft() {
  if (!allocateForm.receivable_id || allocateForm.receivable_id <= 0) return ElMessage.warning("请选择待收款订单"), null
  if (!allocateForm.amount || Number(allocateForm.amount) <= 0) return ElMessage.warning("请输入大于 0 的冲抵金额"), null
  const rid = Number(allocateForm.receivable_id), amount = round2(allocateForm.amount), rec = availableReceivables.value.find(r => r.id === rid)
  return { title: `收款冲抵：${rec ? rec.order_no : `#${rid}`}（${amount.toFixed(2)}）`, payload: { payment_id: allocateForm.payment_id, receivable_id: rid, amount } }
}
async function handleAllocateAction(asDraft: boolean) {
  if (savingAllocate.value) return
  const d = buildAllocateDraft(); if (!d) return
  savingAllocate.value = true
  try {
    if (asDraft) { await upsertDraft(editingAllocateDraftId.value, "PAYMENT_ALLOCATE", d.title, d.payload); ElMessage.success(editingAllocateDraftId.value ? "冲抵草稿已更新" : "冲抵已存为草稿") }
    else { await submitDraftOrApi(editingAllocateDraftId.value, d.title, d.payload, `/api/finance/payments/${d.payload.payment_id}/allocate`, { receivable_id: d.payload.receivable_id, amount: d.payload.amount }); ElMessage.success("收款已用于冲抵应收"); await load() }
    editingAllocateDraftId.value = null; allocateDialog.value = false; await draftBar.value?.reload()
  } catch (e: any) { ElMessage.error(e.message) } finally { savingAllocate.value = false }
}
const openSettleDialog = (c: CustomerCredit) => { Object.assign(settleForm, { credit_id: c.id, settled_amount: round2(c.amount - (c.settled_amount || 0)), notes: "" }); settleDialog.value = true }
async function settleCredit() {
  if (savingSettle.value) return
  if (!settleForm.settled_amount || Number(settleForm.settled_amount) <= 0) return ElMessage.warning("请输入大于 0 的退款金额")
  savingSettle.value = true
  try { await api(`/api/finance/credits/${settleForm.credit_id}/settle`, { method: "POST", body: JSON.stringify({ settled_amount: round2(settleForm.settled_amount), notes: settleForm.notes }) }); ElMessage.success("退款登记完成"); settleDialog.value = false; await load() }
  catch (e: any) { ElMessage.error(e.message) } finally { savingSettle.value = false }
}
async function onEditDraft(draft: DraftRecord) {
  const p = draft.payload || {}
  if (draft.entry_type === "PAYMENT") {
    editingPaymentDraftId.value = draft.id
    Object.assign(paymentForm, { customer_name: String(p.customer_name || ""), amount: round2(Number(p.amount || 0)), payment_date: String(p.payment_date || today()), method: String(p.method || "TRANSFER"), notes: String(p.notes || "") })
    paymentDialog.value = true
  } else if (draft.entry_type === "PAYMENT_ALLOCATE") {
    try {
      if (!paymentRows.value.length) await load()
      const pid = Number(p.payment_id || 0), pay = paymentRows.value.find(i => i.id === pid)
      availableReceivables.value = (await api<Receivable[]>("/api/finance/receivables")).filter(r => (r.status === "OPEN" || r.status === "PARTIAL") && (!pay || r.customer_name === pay.customer_name))
      editingAllocateDraftId.value = draft.id
      Object.assign(allocateForm, { payment_id: pid, receivable_id: p.receivable_id ? Number(p.receivable_id) : undefined, amount: round2(Number(p.amount || 0)) })
      allocateDialog.value = true
    } catch (e: any) { ElMessage.error(e.message) }
  }
}
onMounted(load); useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <DraftUndoBar ref="draftBar" :entry-types="['PAYMENT', 'PAYMENT_ALLOCATE']" @undone="load()" @edit-draft="onEditDraft" @submitted="load()" />
    <div class="metric-grid">
      <div class="metric-card"><div><div class="metric-label">客户未收</div><div class="metric-value">{{ totalReceivable.toFixed(2) }}</div></div><div class="metric-icon"><el-icon><Coin /></el-icon></div></div>
      <div class="metric-card"><div><div class="metric-label">客户已收</div><div class="metric-value">{{ totalSettled.toFixed(2) }}</div></div><div class="metric-icon"><el-icon><Wallet /></el-icon></div></div>
      <div class="metric-card"><div><div class="metric-label">退款 / 贷项</div><div class="metric-value">{{ totalCreditDue.toFixed(2) }}</div></div><div class="metric-icon"><el-icon><RefreshLeft /></el-icon></div></div>
    </div>
    <el-tabs v-model="tab" @tab-change="() => load()"><el-tab-pane label="应收" name="receivables" /><el-tab-pane label="收款" name="payments" /><el-tab-pane label="退款与贷项" name="credits" /></el-tabs>
    <ListToolbar v-model="keyword" :placeholder="tab === 'receivables' ? '搜索订单或客户' : tab === 'credits' ? '搜索退款客户' : '搜索收款客户'" :loading="loading" @refresh="load">
      <el-button v-if="tab === 'payments'" type="primary" @click="openNewPaymentDialog"><el-icon><Plus /></el-icon>新建收款</el-button>
    </ListToolbar>
    <div class="content-card">
      <el-table v-loading="loading" :data="filteredRows" row-key="id" empty-text="暂无数据">
        <template v-if="tab === 'receivables'">
          <el-table-column label="客户" prop="customer_name" min-width="120" /><el-table-column label="订单" prop="order_no" width="150" />
          <el-table-column label="应收金额" prop="amount" width="120" align="right" /><el-table-column label="已收" prop="settled_amount" width="120" align="right" />
          <el-table-column label="退货冲减" width="120" align="right"><template #default="{ row }">{{ (row.credit_offset_amount || 0).toFixed(2) }}</template></el-table-column>
          <el-table-column label="未收" width="120" align="right"><template #default="{ row }">{{ (row.remaining_amount ?? (row.amount - row.settled_amount)).toFixed(2) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }"><el-tag :type="(statusTypes[row.status] as any) || 'info'" size="small">{{ statusLabels[row.status] || row.status }}</el-tag></template></el-table-column>
          <el-table-column label="创建时间" width="170"><template #default="{ row }">{{ formatTime(row.created_at) }}</template></el-table-column>
        </template>
        <template v-else-if="tab === 'credits'">
          <el-table-column label="客户" prop="customer_name" min-width="120" />
          <el-table-column label="处理方式" min-width="150"><template #default="{ row }">{{ kindLabels[row.kind] || row.kind }}</template></el-table-column>
          <el-table-column label="金额" prop="amount" width="120" align="right" /><el-table-column label="已退款/冲减" prop="settled_amount" width="130" align="right" />
          <el-table-column label="状态" width="100"><template #default="{ row }"><el-tag :type="(statusTypes[row.status] as any) || 'info'" size="small">{{ creditStatusLabels[row.status] || statusLabels[row.status] || row.status }}</el-tag></template></el-table-column>
          <el-table-column label="创建时间" width="170"><template #default="{ row }">{{ formatTime(row.created_at) }}</template></el-table-column>
          <el-table-column label="操作" width="100" fixed="right"><template #default="{ row }"><el-button v-if="row.status === 'OPEN' && isAdmin" link type="primary" @click="openSettleDialog(row as any)">登记退款</el-button></template></el-table-column>
        </template>
        <template v-else>
          <el-table-column label="客户" prop="customer_name" min-width="120" /><el-table-column label="收款金额" prop="amount" width="120" align="right" /><el-table-column label="已用于应收" prop="allocated_amount" width="120" align="right" />
          <el-table-column label="收款方式" width="100"><template #default="{ row }">{{ methodLabels[row.method] || row.method }}</template></el-table-column>
          <el-table-column label="收款日期" prop="payment_date" width="120" />
          <el-table-column label="操作" width="100" fixed="right"><template #default="{ row }"><el-button v-if="row.allocated_amount < row.amount" link type="primary" @click="openAllocateDialog(row as any)">冲抵应收</el-button></template></el-table-column>
        </template>
      </el-table>
    </div>

    <el-dialog v-model="paymentDialog" :title="editingPaymentDraftId ? '编辑收款草稿' : '新建收款'" width="520px" :close-on-click-modal="!savingPayment">
      <el-form label-position="top"><div class="form-grid">
        <el-form-item label="客户名称" required class="span-2"><el-input v-model="paymentForm.customer_name" /></el-form-item>
        <el-form-item label="收款金额" required><el-input-number v-model="paymentForm.amount" :min="0" :precision="2" :controls="false" style="width:100%" /></el-form-item>
        <el-form-item label="收款日期" required><el-date-picker v-model="paymentForm.payment_date" type="date" value-format="YYYY-MM-DD" style="width:100%" /></el-form-item>
        <el-form-item label="收款方式"><el-select v-model="paymentForm.method" style="width:100%"><el-option label="银行转账" value="TRANSFER" /><el-option label="现金" value="CASH" /><el-option label="其他" value="OTHER" /></el-select></el-form-item>
        <el-form-item label="备注" class="span-2"><el-input v-model="paymentForm.notes" type="textarea" :rows="2" /></el-form-item>
      </div></el-form>
      <template #footer><el-button :disabled="savingPayment" @click="paymentDialog = false">取消</el-button><el-button :loading="savingPayment" @click="handlePaymentAction(true)">存为草稿</el-button><el-button type="primary" :loading="savingPayment" @click="handlePaymentAction(false)">确认</el-button></template>
    </el-dialog>

    <el-dialog v-model="allocateDialog" :title="editingAllocateDraftId ? '编辑冲抵草稿' : '用收款冲抵应收'" width="500px" :close-on-click-modal="!savingAllocate">
      <el-form label-position="top">
        <el-form-item label="选择客户订单应收" required><el-select v-model="allocateForm.receivable_id" style="width:100%" placeholder="选择待收款订单" @change="onAllocateReceivableChange"><el-option v-for="r in availableReceivables" :key="r.id" :label="`${r.order_no} - ${r.customer_name}（未收 ${(r.remaining_amount ?? (r.amount - r.settled_amount)).toFixed(2)}）`" :value="r.id" /></el-select></el-form-item>
        <el-form-item label="本次冲抵金额" required><el-input-number v-model="allocateForm.amount" :min="0" :precision="2" :controls="false" class="field-compact" /></el-form-item>
      </el-form>
      <template #footer><el-button :disabled="savingAllocate" @click="allocateDialog = false">取消</el-button><el-button :loading="savingAllocate" @click="handleAllocateAction(true)">存为草稿</el-button><el-button type="primary" :loading="savingAllocate" @click="handleAllocateAction(false)">确认冲抵</el-button></template>
    </el-dialog>

    <el-dialog v-model="settleDialog" title="登记客户退款" width="460px" :close-on-click-modal="!savingSettle">
      <el-form label-position="top">
        <el-form-item label="退款金额" required><el-input-number v-model="settleForm.settled_amount" :min="0" :precision="2" :controls="false" class="field-compact" /></el-form-item>
        <el-form-item label="备注"><el-input v-model="settleForm.notes" type="textarea" :rows="2" /></el-form-item>
      </el-form>
      <template #footer><el-button :disabled="savingSettle" @click="settleDialog = false">取消</el-button><el-button type="primary" :loading="savingSettle" @click="settleCredit">确认登记</el-button></template>
    </el-dialog>
  </div>
</template>
