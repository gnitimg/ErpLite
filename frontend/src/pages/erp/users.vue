<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus"
import { onMounted, reactive, ref } from "vue"
import { api, formatTime, useLiveRefresh } from "./api"
import InfoTip from "./components/InfoTip.vue"
import ListToolbar from "./components/ListToolbar.vue"

interface UserRow { id: number; username: string; display_name: string; role: string; active: boolean; created_at: string }

const loading = ref(false), keyword = ref(""), rows = ref<UserRow[]>([]), dialog = ref(false), editing = ref<UserRow | null>(null)
const form = reactive({ username: "", password: "", display_name: "", role: "OPERATOR", active: true })
const roleLabels: Record<string, string> = { ADMIN: "管理员", OPERATOR: "操作员", VIEWER: "只读" }

async function load(silent = false) {
  if (!silent) loading.value = true
  try { rows.value = await api("/api/users") } catch (e: any) { ElMessage.error(e.message) } finally { if (!silent) loading.value = false }
}
const openCreate = () => { editing.value = null; Object.assign(form, { username: "", password: "", display_name: "", role: "OPERATOR", active: true }); dialog.value = true }
const openEdit = (r: UserRow) => { editing.value = r; Object.assign(form, { username: r.username, password: "", display_name: r.display_name, role: r.role, active: r.active }); dialog.value = true }
async function save() {
  try {
    await api(editing.value ? `/api/users/${editing.value.id}` : "/api/users", { method: editing.value ? "PUT" : "POST", body: JSON.stringify(editing.value ? { display_name: form.display_name, role: form.role, active: form.active, password: form.password || undefined } : form) })
    ElMessage.success(editing.value ? "用户已更新" : "用户已创建"); dialog.value = false; await load()
  } catch (e: any) { ElMessage.error(e.message) }
}
async function setActive(row: UserRow, active: boolean) {
  try {
    if (!active) await ElMessageBox.confirm(`确认停用用户 ${row.username}？`, "停用用户", { type: "warning" })
    await api(`/api/users/${row.id}`, { method: "PUT", body: JSON.stringify({ display_name: row.display_name, role: row.role, active }) })
    ElMessage.success(active ? "用户已启用" : "用户已停用"); await load()
  } catch (e: any) { if (e !== "cancel" && e !== "close") ElMessage.error(e.message) }
}
onMounted(load); useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <ListToolbar v-model="keyword" placeholder="搜索用户名" :loading="loading" @refresh="load"><el-button type="primary" @click="openCreate"><el-icon><Plus /></el-icon>新建用户</el-button></ListToolbar>
    <div class="content-card">
      <div class="card-head"><h3>用户管理<InfoTip content="管理系统用户、启用状态和角色权限。" /></h3></div>
      <el-table v-loading="loading" :data="rows.filter(r => r.username.includes(keyword.trim()))" row-key="id" empty-text="暂无用户">
        <el-table-column label="用户名" prop="username" width="160" /><el-table-column label="显示名" prop="display_name" min-width="120" />
        <el-table-column label="角色" width="120"><template #default="{ row }"><el-tag size="small">{{ roleLabels[row.role] || row.role }}</el-tag></template></el-table-column>
        <el-table-column label="状态" width="100"><template #default="{ row }"><el-tag :type="row.active ? 'success' : 'info'" size="small">{{ row.active ? '启用' : '停用' }}</el-tag></template></el-table-column>
        <el-table-column label="创建时间" width="170"><template #default="{ row }">{{ formatTime(row.created_at) }}</template></el-table-column>
        <el-table-column label="操作" width="190" fixed="right">
          <template #default="{ row }"><el-button link type="primary" @click="openEdit(row as any)">编辑</el-button><el-button link :type="row.active ? 'danger' : 'success'" @click="setActive(row as any, !row.active)">{{ row.active ? '停用' : '启用' }}</el-button></template>
        </el-table-column>
      </el-table>
    </div>
    <el-dialog v-model="dialog" :title="editing ? '编辑用户' : '新建用户'" width="520px">
      <el-form label-position="top"><div class="form-grid">
        <el-form-item label="用户名" required><el-input v-model="form.username" :disabled="!!editing" /></el-form-item>
        <el-form-item label="显示名"><el-input v-model="form.display_name" /></el-form-item>
        <el-form-item label="角色"><el-select v-model="form.role" style="width:100%"><el-option label="管理员" value="ADMIN" /><el-option label="操作员" value="OPERATOR" /><el-option label="只读" value="VIEWER" /></el-select></el-form-item>
        <el-form-item v-if="editing" label="账号状态"><el-switch v-model="form.active" active-text="启用" inactive-text="停用" /></el-form-item>
        <el-form-item :label="editing ? '新密码（留空不变）' : '密码'" class="span-2"><el-input v-model="form.password" type="password" show-password /></el-form-item>
      </div></el-form>
      <template #footer><el-button @click="dialog = false">取消</el-button><el-button type="primary" @click="save">确认</el-button></template>
    </el-dialog>
  </div>
</template>
