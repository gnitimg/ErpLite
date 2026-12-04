<script setup lang="ts">
import type { RouteRecordRaw } from "vue-router"
import type { NavigationConfig } from "@/pinia/stores/user"
import { ElMessage, ElMessageBox } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"
import { usePermissionStore } from "@/pinia/stores/permission"
import { useUserStore } from "@/pinia/stores/user"
import { api } from "./api"
import InfoTip from "./components/InfoTip.vue"

interface NumberRule { document_type: string; label: string; prefix: string; next_number: number; digits: number; preview: string }
interface RolePermission { role: string; label: string; read: boolean; business_write: boolean; system_admin: boolean; description: string }
interface NavItem { path: string; title: string; visible: boolean; protected: boolean; children: Array<{ path: string; title: string }> }

const defaultRootOrder = ["/", "/lite-orders", "/lite-purchase", "/lite-production", "/lite-stock-documents", "/lite-inventory", "/lite-settings"]
const activeTab = ref("numbers"), loading = ref(false), savingNumbers = ref(false), savingNavigation = ref(false)
const numberRules = ref<NumberRule[]>([]), rolePermissions = ref<RolePermission[]>([]), navigationItems = ref<NavItem[]>([])
const draggedRoot = ref<number | null>(null), draggedChild = reactive({ rootPath: "", index: -1 })
const userStore = useUserStore(), permissionStore = usePermissionStore(), isAdmin = computed(() => userStore.roles.includes("ADMIN"))

const showErr = (e: unknown) => ElMessage({ type: "error", message: e instanceof Error ? e.message : String(e || "操作失败"), grouping: true })
const routeTitle = (r: RouteRecordRaw) => String(r.meta?.title || r.name || r.path)
const applyOrder = <T extends { path: string }>(items: T[], order: string[]) => { const m = new Map(order.map((p, i) => [p, i])); return [...items].sort((a, b) => (m.get(a.path) ?? Number.MAX_SAFE_INTEGER) - (m.get(b.path) ?? Number.MAX_SAFE_INTEGER)) }
function buildNavigationItems() {
  const c = userStore.navigationConfig
  const roots = permissionStore.routes.filter(r => !r.meta?.hidden).map(r => ({
    path: r.path, title: r.path === "/" ? "工作台" : routeTitle(r), visible: !c.hidden_roots.includes(r.path), protected: ["/", "/lite-settings"].includes(r.path),
    children: applyOrder((r.children || []).filter(ch => !ch.meta?.hidden).map(ch => ({ path: ch.path, title: routeTitle(ch) })), c.child_order[r.path] || [])
  }))
  navigationItems.value = applyOrder(roots, c.root_order.length ? c.root_order : defaultRootOrder)
}
const moveItem = <T>(rows: T[], from: number, to: number) => { if (from >= 0 && to >= 0 && from !== to) rows.splice(to, 0, rows.splice(from, 1)[0]) }
const dropRoot = (t: number) => { if (draggedRoot.value !== null) { moveItem(navigationItems.value, draggedRoot.value, t); draggedRoot.value = null } }
const dropChild = (root: NavItem, t: number) => { if (draggedChild.rootPath === root.path) { moveItem(root.children, draggedChild.index, t); draggedChild.rootPath = ""; draggedChild.index = -1 } }

async function saveNavigation() {
  savingNavigation.value = true
  try {
    const payload: NavigationConfig = { root_order: navigationItems.value.map(i => i.path), hidden_roots: navigationItems.value.filter(i => !i.visible && !i.protected).map(i => i.path), child_order: Object.fromEntries(navigationItems.value.map(i => [i.path, i.children.map(c => c.path)])) }
    await api("/api/v1/users/me/navigation", { method: "PUT", body: JSON.stringify(payload) })
    userStore.setNavigationConfig(payload); ElMessage.success("侧栏布局已保存")
  } catch (e) { showErr(e) } finally { savingNavigation.value = false }
}
async function resetNavigation() {
  try { await ElMessageBox.confirm("恢复后将立即覆盖当前账号保存的侧栏顺序与隐藏设置。", "恢复默认布局", { type: "warning", confirmButtonText: "恢复默认", cancelButtonText: "保留当前布局" }) }
  catch (e) { if (e === "cancel" || e === "close") return; throw e }
  userStore.setNavigationConfig({ root_order: [], hidden_roots: [], child_order: {} }); buildNavigationItems(); await saveNavigation()
}
async function saveNumberRules() {
  if (!isAdmin.value) return
  savingNumbers.value = true
  try {
    numberRules.value = await api("/api/system/document-numbering", { method: "PUT", body: JSON.stringify({ rules: numberRules.value.map(r => ({ document_type: r.document_type, prefix: r.prefix, next_number: Number(r.next_number), digits: Number(r.digits) })) }) })
    ElMessage.success("单号规则已保存，新建单据将立即使用")
  } catch (e) { showErr(e) } finally { savingNumbers.value = false }
}
const numberPreview = (v: unknown) => { const r = v as NumberRule; return `${String(r.prefix || "").toUpperCase()}${Number(r.next_number ?? 0).toString().padStart(Number(r.digits || 6), "0")}` }

onMounted(async () => {
  loading.value = true; buildNavigationItems()
  try { [numberRules.value, rolePermissions.value] = await Promise.all([api<NumberRule[]>("/api/system/document-numbering"), api<RolePermission[]>("/api/system/role-permissions")]) }
  catch (e) { showErr(e) } finally { loading.value = false }
})
</script>

<template>
  <div class="erp-page workflow-settings-page" v-loading="loading">
    <el-tabs v-model="activeTab" class="settings-tabs"><el-tab-pane label="单号规则" name="numbers" /><el-tab-pane label="角色权限" name="roles" /><el-tab-pane label="侧栏布局" name="navigation" /></el-tabs>
    <section v-if="activeTab === 'numbers'" class="content-card">
      <div class="card-head">
        <h3>单号生成规则<InfoTip content="已有单据编号保持不变；待用号码可从 0 开始或重新指定，实际开单时会自动跳过已经使用的编号。" /></h3>
        <div class="card-head-actions"><el-tag v-if="!isAdmin" type="info" effect="plain">只读（仅管理员可修改）</el-tag><el-button type="primary" :disabled="!isAdmin" :loading="savingNumbers" @click="saveNumberRules">保存单号规则</el-button></div>
      </div>
      <el-table :data="numberRules" row-key="document_type">
        <el-table-column prop="label" label="业务单据" min-width="130" />
        <el-table-column label="前缀" width="130"><template #default="{ row }"><el-input v-model="row.prefix" :disabled="!isAdmin" maxlength="12" placeholder="可留空" @input="row.prefix = String(row.prefix).toUpperCase().replace(/[^A-Z0-9-]/g, '')" /></template></el-table-column>
        <el-table-column label="待用号码" width="140"><template #default="{ row }"><el-input-number v-model="row.next_number" :disabled="!isAdmin" :min="0" :max="9999999999" :controls="false" style="width:100%" /></template></el-table-column>
        <el-table-column label="数字位数" width="120"><template #default="{ row }"><el-select v-model="row.digits" :disabled="!isAdmin"><el-option v-for="d in 8" :key="d + 2" :label="`${d + 2} 位`" :value="d + 2" /></el-select></template></el-table-column>
        <el-table-column label="下一张预览" min-width="170"><template #default="{ row }"><span class="number-preview">{{ numberPreview(row) }}</span></template></el-table-column>
      </el-table>
    </section>
    <section v-else-if="activeTab === 'roles'" class="content-card">
      <div class="card-head"><h3>角色权限边界<InfoTip content="权限由后端统一校验；隐藏按钮只能改善界面，不能替代接口鉴权。" /></h3></div>
      <el-table :data="rolePermissions" row-key="role">
        <el-table-column prop="label" label="身份" width="130"><template #default="{ row }"><el-tag>{{ row.label }}</el-tag></template></el-table-column>
        <el-table-column label="查看" width="100" align="center"><template #default="{ row }"><el-icon :color="row.read ? '#22a06b' : '#c0c4cc'"><Check /></el-icon></template></el-table-column>
        <el-table-column label="业务操作" width="120" align="center"><template #default="{ row }"><el-icon :color="row.business_write ? '#22a06b' : '#c0c4cc'"><Check v-if="row.business_write" /><Close v-else /></el-icon></template></el-table-column>
        <el-table-column label="系统管理" width="120" align="center"><template #default="{ row }"><el-icon :color="row.system_admin ? '#22a06b' : '#c0c4cc'"><Check v-if="row.system_admin" /><Close v-else /></el-icon></template></el-table-column>
        <el-table-column prop="description" label="权限说明" min-width="360" />
      </el-table>
    </section>
    <section v-else class="content-card navigation-card">
      <div class="card-head">
        <h3>我的侧栏布局<InfoTip content="拖动分组或二级菜单调整顺序；工作台和设置为固定入口，不能隐藏。此设置跟随当前账号。" /></h3>
        <div class="navigation-actions"><el-button @click="resetNavigation">恢复默认</el-button><el-button type="primary" :loading="savingNavigation" @click="saveNavigation">保存布局</el-button></div>
      </div>
      <div class="navigation-list">
        <article v-for="(root, ri) in navigationItems" :key="root.path" class="navigation-group" draggable="true" @dragstart="draggedRoot = ri" @dragover.prevent @drop="dropRoot(ri)">
          <header><el-icon class="drag-handle"><Rank /></el-icon><strong>{{ root.title }}</strong><el-switch v-model="root.visible" :disabled="root.protected" active-text="显示" inactive-text="隐藏" /></header>
          <div v-if="root.children.length" class="navigation-children">
            <div v-for="(c, ci) in root.children" :key="c.path" draggable="true" @dragstart.stop="draggedChild.rootPath = root.path; draggedChild.index = ci" @dragover.prevent.stop @drop.stop="dropChild(root, ci)"><el-icon><Rank /></el-icon><span>{{ c.title }}</span></div>
          </div>
        </article>
      </div>
    </section>
  </div>
</template>

<style scoped>
.settings-tabs { margin-bottom: 14px; padding: 0 20px; border: 1px solid var(--el-border-color-lighter); border-radius: 10px; background: var(--el-bg-color); :deep(.el-tabs__header) { margin: 0; } :deep(.el-tabs__content) { display: none; } }
.number-preview { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-weight: 700; letter-spacing: .04em; }
.navigation-actions { display: flex; gap: 10px; .el-button + .el-button { margin-left: 0; } }
.navigation-list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; padding: 4px 0; }
.navigation-group { overflow: hidden; border: 1px solid var(--el-border-color-lighter); border-radius: 8px; background: var(--el-bg-color); > header { display: grid; grid-template-columns: auto 1fr auto; align-items: center; gap: 10px; padding: 13px 15px; background: var(--el-fill-color-light); cursor: grab; } }
.drag-handle, .navigation-children .el-icon { color: var(--el-text-color-placeholder); cursor: grab; }
.navigation-children { display: grid; padding: 7px 14px 12px 38px; > div { display: flex; align-items: center; gap: 9px; min-height: 36px; padding: 0 8px; border-bottom: 1px dashed var(--el-border-color-lighter); cursor: grab; &:last-child { border-bottom: 0; } } }
@media (max-width: 720px) { .navigation-list { grid-template-columns: 1fr; } }
</style>
