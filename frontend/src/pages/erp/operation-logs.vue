<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"
import { api, formatTime, useLiveRefresh } from "./api"
import ListToolbar from "./components/ListToolbar.vue"

const loading = ref(false), rows = ref<any[]>([]), actions = ref<string[]>([]), keyword = ref(""), filterDrawer = ref(false)
const filters = reactive({ action: "", status: "", dateRange: [] as string[] })
const activeFilterCount = computed(() => Number(Boolean(filters.action)) + Number(Boolean(filters.status)) + Number(filters.dateRange.length === 2))
const statusTag = (r: any) => ({ SUCCESS: { label: "成功", type: "success" as const }, FAILED: { label: "失败", type: "danger" as const } }[r.status as string] || { label: r.status, type: "info" as const })

async function load(silent = false) {
  if (!silent) loading.value = true
  const p = new URLSearchParams()
  if (keyword.value.trim()) p.set("keyword", keyword.value.trim())
  if (filters.action) p.set("action", filters.action)
  if (filters.status) p.set("status", filters.status)
  if (filters.dateRange.length === 2) { p.set("start_date", filters.dateRange[0]); p.set("end_date", filters.dateRange[1]) }
  try { rows.value = await api(`/api/operation-logs?${p}`) } catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
onMounted(() => { api("/api/operation-logs/actions").then(a => { actions.value = a }).catch(() => { actions.value = [] }); load() })
useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <ListToolbar v-model="keyword" placeholder="搜索操作或对象" :filter-count="activeFilterCount" :loading="loading" @search="load" @filter="filterDrawer = true" @refresh="load" />
    <div class="content-card">
      <div class="card-head"><h3>操作日志</h3><span>共 {{ rows.length }} 条</span></div>
      <el-table v-loading="loading" :data="rows">
        <el-table-column type="expand" width="42"><template #default="{ row }"><el-descriptions :column="1" border style="margin:12px 20px"><el-descriptions-item label="客户端 IP">{{ row.ip_address || '-' }}</el-descriptions-item><el-descriptions-item label="请求路径">{{ row.method }} {{ row.path }}</el-descriptions-item><el-descriptions-item label="技术详情">{{ row.detail || '-' }}</el-descriptions-item></el-descriptions></template></el-table-column>
        <el-table-column label="时间" width="165"><template #default="{ row }"><span class="muted">{{ formatTime(row.created_at) }}</span></template></el-table-column>
        <el-table-column label="用户" width="110"><template #default="{ row }"><strong>{{ row.username || '-' }}</strong></template></el-table-column>
        <el-table-column label="操作" width="110"><template #default="{ row }"><el-tag effect="plain" size="small">{{ row.action || '-' }}</el-tag></template></el-table-column>
        <el-table-column label="操作对象" min-width="200"><template #default="{ row }"><span>{{ row.target || '-' }}</span></template></el-table-column>
        <el-table-column label="状态" width="90"><template #default="{ row }"><el-tag :type="statusTag(row).type" effect="light" size="small">{{ statusTag(row).label }}</el-tag></template></el-table-column>
      </el-table>
    </div>
    <el-drawer v-model="filterDrawer" title="筛选操作日志" size="min(420px, 92vw)">
      <el-form label-position="top">
        <el-form-item label="操作类型"><el-select v-model="filters.action" clearable placeholder="全部操作" style="width:100%"><el-option v-for="a in actions" :key="a" :label="a" :value="a" /></el-select></el-form-item>
        <el-form-item label="状态"><el-select v-model="filters.status" clearable placeholder="全部状态" style="width:100%"><el-option label="成功" value="SUCCESS" /><el-option label="失败" value="FAILED" /></el-select></el-form-item>
        <el-form-item label="时间范围"><el-date-picker v-model="filters.dateRange" type="daterange" value-format="YYYY-MM-DD" start-placeholder="开始日期" end-placeholder="结束日期" range-separator="至" style="width:100%" /></el-form-item>
        <div class="filter-drawer-footer"><el-button @click="Object.assign(filters, { action: '', status: '', dateRange: [] }); filterDrawer = false; load()">重置</el-button><el-button type="primary" @click="filterDrawer = false; load()">应用筛选</el-button></div>
      </el-form>
    </el-drawer>
  </div>
</template>
