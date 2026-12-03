<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus"
import { onMounted, reactive, ref } from "vue"
import { api, useLiveRefresh } from "./api"
import DraftUndoBar, { type DraftRecord } from "./components/DraftUndoBar.vue"
import InfoTip from "./components/InfoTip.vue"
import ListToolbar from "./components/ListToolbar.vue"

interface Commitment {
  id: number
  part_id: number
  part_sku: string
  part_name: string
  unit: string
  supplier_text: string
  quantity: number
  expected_arrival_at: string
  status: string
  notes: string
  created_at: string
  updated_at: string
}

const loading = ref(false)
const saving = ref(false)
const arriving = ref(false)
const keyword = ref("")
const rows = ref<Commitment[]>([])
const dialog = ref(false)
const arriveDialog = ref(false)
const arriveTarget = ref<Commitment | null>(null)
const arriveReceiveStock = ref(true)
const editingDraftId = ref<number | null>(null)
const draftBarRef = ref<InstanceType<typeof DraftUndoBar> | null>(null)
const form = reactive({
  part_id: undefined as unknown as number,
  supplier_text: "",
  quantity: 0,
  expected_arrival_date: "",
  notes: ""
})
const parts = ref<{ id: number; sku: string; name: string }[]>([])

const statusLabels: Record<string, string> = { PLANNED: "待到货", ARRIVED: "已到货", CANCELLED: "已取消" }
const statusTypes: Record<string, string> = { PLANNED: "warning", ARRIVED: "success", CANCELLED: "info" }

const filteredRows = ref<Commitment[]>([])
function applyFilter() {
  const token = keyword.value.trim().toLowerCase()
  filteredRows.value = rows.value.filter(r => !token || `#${r.id} ${r.part_sku} ${r.part_name} ${r.supplier_text}`.toLowerCase().includes(token))
}

async function loadParts() {
  const data = await api<any>("/api/parts")
  const list = Array.isArray(data) ? data : (data?.items || [])
  parts.value = list.map((p: any) => ({ id: p.id, sku: p.sku, name: p.name }))
}

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    rows.value = await api("/api/purchase/commitments")
    applyFilter()
    if (!parts.value.length) {
      await loadParts()
    }
    if (!silent) {
      draftBarRef.value?.reload()
    }
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    if (!silent) loading.value = false
  }
}

async function openCreate() {
  form.part_id = undefined as unknown as number
  form.supplier_text = ""
  form.quantity = 0
  form.expected_arrival_date = ""
  form.notes = ""
  dialog.value = true
  try {
    await loadParts()
  } catch (error: any) {
    ElMessage.error(error.message)
  }
}

async function save() {
  if (!form.part_id) {
    ElMessage.warning("请选择原料")
    return
  }
  if (!(Number(form.quantity) > 0)) {
    ElMessage.warning("请填写大于 0 的采购数量")
    return
  }
  if (!form.expected_arrival_date) {
    ElMessage.warning("请选择预计到货日期")
    return
  }
  saving.value = true
  try {
    await api("/api/purchase/commitments", {
      method: "POST",
      body: JSON.stringify(form)
    })
    ElMessage.success("采购预计到货已登记")
    dialog.value = false
    await load()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    saving.value = false
  }
}

function openArrive(row: Commitment) {
  editingDraftId.value = null
  arriveTarget.value = row
  arriveReceiveStock.value = true
  arriveDialog.value = true
}

async function confirmArrive() {
  if (!arriveTarget.value) return
  arriving.value = true
  try {
    const payload = {
      status: "ARRIVED",
      receive_stock: arriveReceiveStock.value
    }
    if (editingDraftId.value) {
      await api(`/api/drafts/${editingDraftId.value}`, {
        method: "PUT",
        body: JSON.stringify({
          title: `采购到货 #${arriveTarget.value.id}（${arriveTarget.value.part_name}）`,
          payload: { commitment_id: arriveTarget.value.id, ...payload }
        })
      })
      await api(`/api/drafts/${editingDraftId.value}/submit`, { method: "POST" })
      editingDraftId.value = null
    } else {
      await api(`/api/purchase/commitments/${arriveTarget.value.id}/status`, {
        method: "PUT",
        body: JSON.stringify(payload)
      })
    }
    ElMessage.success(arriveReceiveStock.value ? "已标记到货并完成采购入库" : "已标记到货")
    arriveDialog.value = false
    await load()
    draftBarRef.value?.reload()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    arriving.value = false
  }
}

async function editDraft(draft: DraftRecord) {
  const commitmentId = Number(draft.payload?.commitment_id)
  if (!commitmentId) {
    ElMessage.warning("草稿缺少采购到货记录信息")
    return
  }
  if (!rows.value.length) await load()
  const target = rows.value.find(row => row.id === commitmentId)
  if (!target) {
    ElMessage.warning(`未找到采购到货记录 #${commitmentId}`)
    return
  }
  editingDraftId.value = draft.id
  arriveTarget.value = target
  arriveReceiveStock.value = draft.payload?.receive_stock !== false
  arriveDialog.value = true
}

async function cancelCommitment(row: Commitment) {
  try {
    await ElMessageBox.confirm(`确认取消 #${row.id}（${row.part_sku}）的预计到货？`, "取消预计到货", { type: "warning" })
    await api(`/api/purchase/commitments/${row.id}/status`, {
      method: "PUT",
      body: JSON.stringify({ status: "CANCELLED" })
    })
    ElMessage.success("预计到货已取消")
    await load()
  } catch (error: any) {
    if (error !== "cancel" && error !== "close") ElMessage.error(error.message)
  }
}

onMounted(load)
useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <ListToolbar v-model="keyword" placeholder="搜索原料、供应商" :loading="loading" @refresh="load" @update:model-value="applyFilter">
      <el-button type="primary" @click="openCreate">
        <el-icon><Plus /></el-icon>登记预计到货
      </el-button>
    </ListToolbar>

    <DraftUndoBar
      ref="draftBarRef"
      :entry-types="['PURCHASE_ARRIVAL']"
      @edit-draft="editDraft"
      @undone="() => load()"
      @submitted="() => load()"
    />

    <div class="content-card">
      <div class="card-head">
        <h3>
          到货登记
          <InfoTip content="登记采购数量和预计到货日期后，系统会自动更新排产预计完成日期。" />
        </h3>
      </div>
      <el-table v-loading="loading" :data="filteredRows" row-key="id" empty-text="暂无到货登记">
        <el-table-column label="原料" min-width="180">
          <template #default="{ row }">{{ row.part_sku }} {{ row.part_name }}</template>
        </el-table-column>
        <el-table-column label="供应商" prop="supplier_text" width="120" />
        <el-table-column label="数量" width="110" align="right">
          <template #default="{ row }">{{ row.quantity }} {{ row.unit }}</template>
        </el-table-column>
        <el-table-column label="预计到货" width="120">
          <template #default="{ row }">{{ row.expected_arrival_at?.slice(0, 10) }}</template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="(statusTypes[row.status] as any) || 'info'" size="small">{{ statusLabels[row.status] || row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="160" fixed="right">
          <template #default="{ row }">
            <el-button v-if="row.status === 'PLANNED'" link type="success" @click="openArrive(row as any)">确认到货</el-button>
            <el-button v-if="row.status === 'PLANNED'" link type="danger" @click="cancelCommitment(row as any)">取消</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-dialog v-model="dialog" title="登记采购预计到货" width="520px">
      <el-form label-position="top">
        <div class="form-grid">
          <el-form-item label="原料" required class="span-2">
            <el-select v-model="form.part_id" filterable placeholder="选择原料" style="width:100%">
              <el-option v-for="p in parts" :key="p.id" :label="`${p.sku} ${p.name}`" :value="p.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="数量" required><el-input-number v-model="form.quantity" :min="0" :controls="false" style="width:100%" /></el-form-item>
          <el-form-item label="预计到货日期" required><el-date-picker v-model="form.expected_arrival_date" type="date" value-format="YYYY-MM-DD" style="width:100%" /></el-form-item>
          <el-form-item label="供应商" class="span-2"><el-input v-model="form.supplier_text" placeholder="可选" /></el-form-item>
          <el-form-item label="备注" class="span-2"><el-input v-model="form.notes" type="textarea" :rows="2" /></el-form-item>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="dialog = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">确认</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="arriveDialog"
      title="到货确认"
      width="420px"
      @close="editingDraftId = null"
    >
      <template v-if="arriveTarget">
        <p style="margin: 0 0 14px">
          确认标记 <strong>#{{ arriveTarget.id }}</strong>（{{ arriveTarget.part_sku }} {{ arriveTarget.part_name }}，{{ arriveTarget.quantity }} {{ arriveTarget.unit }}）已到货？
        </p>
        <el-checkbox v-model="arriveReceiveStock">到货时同时办理采购入库</el-checkbox>
      </template>
      <template #footer>
        <el-button @click="arriveDialog = false">取消</el-button>
        <el-button type="primary" :loading="arriving" @click="confirmArrive">确认到货</el-button>
      </template>
    </el-dialog>
  </div>
</template>
