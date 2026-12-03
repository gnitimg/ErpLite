<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus"
import { computed, onMounted, onUnmounted, ref } from "vue"
import { api, useLiveRefresh } from "../api"

export interface DraftRecord {
  id: number
  entry_type: string
  status: "DRAFT" | "SUBMITTED"
  title: string
  payload: Record<string, any>
  target_entity_type?: string
  target_entity_id?: number | null
  submitted_at?: string | null
  can_undo: boolean
  undo_remaining_seconds: number
  created_at: string
  updated_at: string
}

const props = defineProps<{
  entryTypes: string[]
}>()

const emit = defineEmits<{
  (e: "edit-draft", draft: DraftRecord): void
  (e: "undone", draft: DraftRecord): void
  (e: "submitted", result: any): void
}>()

const loading = ref(false)
const busyId = ref<number | null>(null)
const items = ref<DraftRecord[]>([])
const tickNow = ref(Date.now())
let timer: ReturnType<typeof setInterval> | undefined

const drafts = computed(() => items.value.filter(row => row.status === "DRAFT"))
const undoable = computed(() =>
  items.value.filter((row) => {
    if (row.status !== "SUBMITTED" || !row.can_undo || !row.submitted_at) return false
    const elapsed = (tickNow.value - new Date(row.submitted_at).getTime()) / 1000
    return elapsed <= 300
  })
)

function remainingText(row: DraftRecord) {
  if (!row.submitted_at) return "00:00"
  const elapsed = Math.floor((tickNow.value - new Date(row.submitted_at).getTime()) / 1000)
  const left = Math.max(300 - elapsed, 0)
  const mm = String(Math.floor(left / 60)).padStart(2, "0")
  const ss = String(left % 60).padStart(2, "0")
  return `${mm}:${ss}`
}

async function load() {
  if (!props.entryTypes.length) return
  loading.value = true
  try {
    const query = encodeURIComponent(props.entryTypes.join(","))
    items.value = await api<DraftRecord[]>(`/api/drafts?entry_type=${query}&include_submitted=true`)
  } catch {
    items.value = []
  } finally {
    loading.value = false
  }
}

async function submitRow(row: DraftRecord) {
  busyId.value = row.id
  try {
    const res = await api(`/api/drafts/${row.id}/submit`, { method: "POST" })
    ElMessage.success(`已提交：${row.title}`)
    await load()
    emit("submitted", res)
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    busyId.value = null
  }
}

async function deleteRow(row: DraftRecord) {
  busyId.value = row.id
  try {
    await api(`/api/drafts/${row.id}`, { method: "DELETE" })
    ElMessage.success("草稿已删除")
    await load()
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    busyId.value = null
  }
}

async function undoRow(row: DraftRecord) {
  try {
    await ElMessageBox.confirm(
      `确认将“${row.title}”撤回至草稿状态？本次提交造成的数据库变更将自动撤销，撤回后可继续编辑。`,
      "5 分钟内撤回至草稿",
      { type: "warning", confirmButtonText: "确认撤回", cancelButtonText: "取消" }
    )
    busyId.value = row.id
    const res = await api<{ ok: boolean, draft: DraftRecord }>(`/api/drafts/${row.id}/undo`, {
      method: "POST"
    })
    ElMessage.success("已撤回至草稿状态，数据变更已撤销，可继续编辑")
    await load()
    emit("undone", res.draft)
    emit("edit-draft", res.draft)
  } catch (error: any) {
    if (error !== "cancel" && error !== "close") ElMessage.error(error.message)
  } finally {
    busyId.value = null
  }
}

onMounted(() => {
  load()
  timer = setInterval(() => {
    tickNow.value = Date.now()
  }, 1000)
})

onUnmounted(() => {
  if (timer) clearInterval(timer)
})

useLiveRefresh(load)
defineExpose({ reload: load })
</script>

<template>
  <div v-if="drafts.length || undoable.length" class="draft-undo-bar">
    <div v-if="drafts.length" class="draft-section">
      <div class="draft-head">
        <el-tag type="info" size="small" effect="plain">我的草稿（{{ drafts.length }}）</el-tag>
        <span>草稿尚未写入正式业务账，可继续编辑或直接提交</span>
      </div>
      <div class="draft-list">
        <div v-for="row in drafts" :key="row.id" class="draft-chip">
          <span class="draft-title">{{ row.title }}</span>
          <el-button link type="primary" size="small" :disabled="busyId === row.id" @click="emit('edit-draft', row)">
            继续编辑
          </el-button>
          <el-button link type="success" size="small" :loading="busyId === row.id" @click="submitRow(row)">
            直接提交
          </el-button>
          <el-button link type="danger" size="small" :disabled="busyId === row.id" @click="deleteRow(row)">
            删除
          </el-button>
        </div>
      </div>
    </div>

    <div v-if="undoable.length" class="draft-section">
      <div class="draft-head">
        <el-tag type="warning" size="small" effect="light">5 分钟内可撤回（{{ undoable.length }}）</el-tag>
        <span>发现登记错误可在 5 分钟内撤回至草稿并撤销本次数据库变更</span>
      </div>
      <div class="draft-list">
        <div v-for="row in undoable" :key="row.id" class="draft-chip undo-chip">
          <span class="draft-title">{{ row.title }}</span>
          <span class="mono countdown">{{ remainingText(row) }}</span>
          <el-button link type="warning" size="small" :loading="busyId === row.id" @click="undoRow(row)">
            撤回至草稿
          </el-button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.draft-undo-bar {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 14px;
  margin-bottom: 12px;
  border: 1px solid var(--el-border-color-light);
  border-radius: 8px;
  background: var(--el-fill-color-lighter);
}
.draft-head {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-bottom: 6px;
}
.draft-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.draft-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--el-border-color);
  background: var(--el-bg-color);
  font-size: 13px;
}
.undo-chip {
  border-color: var(--el-color-warning-light-5);
}
.draft-title {
  font-weight: 500;
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.countdown {
  font-size: 12px;
  color: var(--el-color-warning-dark-2);
}
</style>
