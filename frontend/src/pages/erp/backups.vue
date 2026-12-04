<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"
import { api, apiBlob, formatTime, useLiveRefresh } from "./api"
import InfoTip from "./components/InfoTip.vue"
import ListToolbar from "./components/ListToolbar.vue"

interface BackupRow { filename: string; created_at: string; backup_type: "MANUAL" | "PRE_RESTORE" | "AUTO"; source_backup?: string | null; size_bytes: number; table_counts: Record<string, number>; total_records: number }

const loading = ref(false), creating = ref(false), restoring = ref(""), restoreDialog = ref(false), restoreTarget = ref<BackupRow | null>(null)
const restoreDownloaded = ref(false), restoreDownloading = ref(false), restoreDownloadedFile = ref(""), restoreConfirmInput = ref("")
const filterDrawer = ref(false), keyword = ref(""), rows = ref<BackupRow[]>([]), filters = reactive({ backupType: "", dateRange: [] as string[] })
const typeLabels: Record<string, string> = { MANUAL: "手动备份", PRE_RESTORE: "恢复前自动备份", AUTO: "操作后自动备份" }
const activeFilterCount = computed(() => Number(Boolean(filters.backupType)) + Number(filters.dateRange.length === 2))
const totalSize = computed(() => rows.value.reduce((s, r) => s + r.size_bytes, 0))
const latestBackup = computed(() => rows.value[0])
const filteredRows = computed(() => {
  const k = keyword.value.trim().toLowerCase()
  return rows.value.filter(r => (!k || `${r.filename} ${typeLabels[r.backup_type] || ""}`.toLowerCase().includes(k)) && (!filters.backupType || r.backup_type === filters.backupType) && (filters.dateRange.length !== 2 || (r.created_at.slice(0, 10) >= filters.dateRange[0] && r.created_at.slice(0, 10) <= filters.dateRange[1])))
})
const formatBytes = (v: number) => v < 1024 ? `${v} B` : v < 1048576 ? `${(v / 1024).toFixed(1)} KB` : `${(v / 1048576).toFixed(1)} MB`

async function load(silent = false) {
  if (!silent) loading.value = true
  try { rows.value = await api("/api/backups") } catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
async function createBackup() {
  creating.value = true
  try { const b: BackupRow = await api("/api/backups", { method: "POST" }); ElMessage.success(`备份已创建：${b.filename}`); await load() }
  catch (e: any) { ElMessage.error(e.message) } finally { creating.value = false }
}
async function download(row: any) {
  try {
    const url = URL.createObjectURL(await apiBlob(`/api/backups/${encodeURIComponent(row.filename)}/download`))
    const a = document.createElement("a"); a.href = url; a.download = row.filename; a.click(); URL.revokeObjectURL(url)
  } catch (e: any) { ElMessage.error(e.message || "下载失败") }
}
const openRestoreDialog = (row: any) => { restoreTarget.value = row as BackupRow; restoreDownloaded.value = false; restoreDownloading.value = false; restoreDownloadedFile.value = ""; restoreConfirmInput.value = ""; restoreDialog.value = true }
async function downloadBeforeRestore() {
  if (!restoreTarget.value) return
  restoreDownloading.value = true
  try { const cur: BackupRow = await api("/api/backups", { method: "POST" }); await download(cur); restoreDownloadedFile.value = cur.filename; restoreDownloaded.value = true; ElMessage.success(`当前数据快照已下载到本地：${cur.filename}`); await load(true) }
  catch (e: any) { ElMessage.error(e.message || "下载当前数据失败，暂不可执行回退") } finally { restoreDownloading.value = false }
}
async function confirmRestore() {
  if (!restoreTarget.value || !restoreDownloaded.value) return
  if (restoreConfirmInput.value.trim() !== restoreTarget.value.filename) return ElMessage.warning("输入的目标备份文件名不一致")
  const target = restoreTarget.value; restoring.value = target.filename
  try {
    const res = await api(`/api/backups/${encodeURIComponent(target.filename)}/restore`, { method: "POST", body: JSON.stringify({ confirm_filename: restoreConfirmInput.value.trim() }) })
    restoreDialog.value = false; ElMessage.success(`数据已回退恢复；恢复前快照：${res.safety_backup.filename}`); await load()
  } catch (e: any) { ElMessage.error(e.message) } finally { restoring.value = "" }
}
onMounted(load); useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <div class="metric-grid">
      <div class="metric-card"><div><div class="metric-label">可用备份</div><div class="metric-value">{{ rows.length }}</div></div><div class="metric-icon"><el-icon><FolderOpened /></el-icon></div></div>
      <div class="metric-card"><div><div class="metric-label">备份占用</div><div class="metric-value">{{ formatBytes(totalSize) }}</div></div><div class="metric-icon"><el-icon><Coin /></el-icon></div></div>
      <div class="metric-card"><div><div class="metric-label">最近备份</div><div class="metric-value" style="font-size:18px">{{ latestBackup ? formatTime(latestBackup.created_at) : '暂无' }}</div></div><div class="metric-icon"><el-icon><Clock /></el-icon></div></div>
    </div>
    <ListToolbar v-model="keyword" placeholder="搜索备份文件名或类型" :filter-count="activeFilterCount" :loading="loading" @filter="filterDrawer = true" @refresh="load">
      <el-button type="primary" :loading="creating" @click="createBackup"><el-icon><DocumentAdd /></el-icon>立即备份</el-button>
    </ListToolbar>
    <div class="content-card">
      <div class="card-head"><h3>数据备份<InfoTip content="每次业务写操作成功后会自动生成操作后快照（默认保留最近 50 份），也可手动创建并下载留存。恢复会覆盖当前数据，但系统会先自动生成安全快照。" /></h3></div>
      <el-table v-loading="loading" :data="filteredRows" row-key="filename" empty-text="暂无符合条件的数据备份">
        <el-table-column label="备份文件" min-width="310"><template #default="{ row }"><div class="sku-cell"><strong class="mono">{{ row.filename }}</strong><span v-if="row.backup_type === 'PRE_RESTORE' && row.source_backup">恢复目标：{{ row.source_backup }}</span><span v-else-if="row.backup_type === 'AUTO' && row.source_backup">触发操作：{{ row.source_backup }}</span><span v-else>完整业务数据快照</span></div></template></el-table-column>
        <el-table-column label="类型" width="145"><template #default="{ row }"><el-tag :type="row.backup_type === 'PRE_RESTORE' ? 'warning' : row.backup_type === 'AUTO' ? 'info' : 'success'" effect="light" size="small">{{ typeLabels[row.backup_type] || row.backup_type }}</el-tag></template></el-table-column>
        <el-table-column label="创建时间" width="175"><template #default="{ row }">{{ formatTime(row.created_at) }}</template></el-table-column>
        <el-table-column label="数据量" width="110" align="right"><template #default="{ row }">{{ row.total_records }} 条</template></el-table-column>
        <el-table-column label="文件大小" width="105" align="right"><template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template></el-table-column>
        <el-table-column label="操作" width="150" fixed="right"><template #default="{ row }"><el-button link type="primary" @click="download(row)">下载</el-button><el-button link type="danger" :loading="restoring === row.filename" @click="openRestoreDialog(row)">回退恢复</el-button></template></el-table-column>
      </el-table>
    </div>
    <el-drawer v-model="filterDrawer" title="筛选数据备份" size="min(420px, 92vw)">
      <el-form label-position="top">
        <el-form-item label="备份类型"><el-select v-model="filters.backupType" clearable placeholder="全部类型" style="width:100%"><el-option label="手动备份" value="MANUAL" /><el-option label="操作后自动备份" value="AUTO" /><el-option label="恢复前自动备份" value="PRE_RESTORE" /></el-select></el-form-item>
        <el-form-item label="创建日期"><el-date-picker v-model="filters.dateRange" type="daterange" value-format="YYYY-MM-DD" start-placeholder="开始日期" end-placeholder="结束日期" range-separator="至" style="width:100%" /></el-form-item>
        <div class="filter-drawer-footer"><el-button @click="filters.backupType = ''; filters.dateRange = []; filterDrawer = false">重置</el-button><el-button type="primary" @click="filterDrawer = false">应用筛选</el-button></div>
      </el-form>
    </el-drawer>
    <el-dialog v-model="restoreDialog" title="管理员数据库回退确认" width="min(520px, 92vw)" destroy-on-close>
      <div v-if="restoreTarget" style="display:flex;flex-direction:column;gap:14px">
        <el-alert type="warning" :closable="false" show-icon title="高危操作：回退将用历史快照覆盖当前全部业务数据" description="为防止误覆盖，请先点击下方按钮把当前最新数据下载到本地留存，再输入目标文件名确认回退。" />
        <div><div style="font-weight:600;margin-bottom:6px">第一步：下载当前数据到本地（必选）</div><div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap"><el-button type="primary" :loading="restoreDownloading" @click="downloadBeforeRestore"><el-icon><Download /></el-icon>{{ restoreDownloaded ? '重新下载当前数据' : '下载当前数据到本地' }}</el-button><el-tag v-if="restoreDownloaded" type="success" effect="light">已下载：{{ restoreDownloadedFile }}</el-tag><el-tag v-else type="info" effect="plain">尚未下载</el-tag></div></div>
        <div><div style="font-weight:600;margin-bottom:6px">第二步：输入目标快照文件名并确认回退</div><div style="font-size:12px;color:var(--el-text-color-secondary);margin-bottom:6px">目标文件：<span class="mono">{{ restoreTarget.filename }}</span></div><el-input v-model.trim="restoreConfirmInput" :disabled="!restoreDownloaded" :placeholder="restoreDownloaded ? restoreTarget.filename : '请先完成第一步下载当前数据到本地'" /></div>
      </div>
      <template #footer><el-button @click="restoreDialog = false">取消</el-button><el-button type="danger" :disabled="!restoreDownloaded || restoreConfirmInput.trim() !== restoreTarget?.filename" :loading="Boolean(restoreTarget && restoring === restoreTarget.filename)" @click="confirmRestore">确认回退恢复</el-button></template>
    </el-dialog>
  </div>
</template>
