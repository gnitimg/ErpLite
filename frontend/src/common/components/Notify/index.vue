<script lang="ts" setup>
import type { DataChangeEvent } from "@/pages/erp/api"
import type { NotifyItem } from "./type"
import { Bell } from "@element-plus/icons-vue"
import { ElNotification } from "element-plus"
import { computed, getCurrentInstance, onBeforeUnmount, onMounted, ref } from "vue"
import { getToken } from "@/common/utils/local-storage"
import { api, formatTime, subscribeDataChanges, syncDataEpoch } from "@/pages/erp/api"
import { messageData, notifyData, todoData } from "./data"
import List from "./List.vue"

interface Rec { id: number; actor: string; action: string; category: "ROLLBACK" | "UNDO" | "DELETE" | "ADD" | "UPDATE"; verb: string; level: "primary" | "success" | "info" | "warning" | "danger"; summary: string; message: string; created_at: string | null }

const activeName = ref<"全部变更" | "回退/撤回/删除">("全部变更")
const unreadCount = ref(0)
const records = ref<Rec[]>([])
const router = getCurrentInstance()?.appContext.config.globalProperties.$router
const seenIds = new Set<number>()
let latestId = 0, fetching = false, pendingFetch = false, pendingFullReload = false
let unsubscribeRealtime: (() => void) | undefined

const toItem = (r: Rec): NotifyItem => ({
  title: `${r.actor} ${r.verb}「${r.action}」`,
  datetime: formatTime(r.created_at || undefined),
  description: `${r.summary ? `${r.summary}，` : ""}请及时检查`,
  status: r.level,
  extra: r.category === "ROLLBACK" ? "全局回退" : r.verb
})
const allItems = computed<NotifyItem[]>(() => [...records.value.map(toItem), ...notifyData, ...messageData, ...todoData])
const criticalItems = computed<NotifyItem[]>(() => records.value.filter(i => ["ROLLBACK", "UNDO", "DELETE"].includes(i.category)).map(toItem))
const data = computed(() => [
  { name: "全部变更" as const, type: "primary" as const, list: allItems.value },
  { name: "回退/撤回/删除" as const, type: "danger" as const, list: criticalItems.value }
])

async function fetchNotifications(initial: boolean, fullReload = false) {
  if (!getToken()) return
  if (fetching) { pendingFetch = true; pendingFullReload ||= fullReload; return }
  fetching = true
  try {
    const q = (initial || fullReload || latestId <= 0) ? "/api/notifications?limit=30" : `/api/notifications?after_id=${latestId}&limit=30`
    const res = await api<{ epoch: number; latest_id: number; items: Rec[] }>(q)
    syncDataEpoch(res.epoch)
    latestId = Math.max(latestId, Number(res.latest_id || 0))
    const incoming = Array.isArray(res.items) ? res.items : []
    if (initial) {
      records.value = incoming.slice(0, 100); seenIds.clear()
      for (const item of records.value) { seenIds.add(item.id); latestId = Math.max(latestId, item.id) }
      return
    }
    for (const item of incoming.filter(i => !seenIds.has(i.id)).sort((a, b) => a.id - b.id)) {
      seenIds.add(item.id); latestId = Math.max(latestId, item.id)
      records.value = [item, ...records.value].slice(0, 100); unreadCount.value += 1
      const rb = item.category === "ROLLBACK"
      ElNotification({ title: rb ? "全局数据回退提醒" : "实时数据变更提醒", message: `${item.message}，请及时检查`, type: rb ? "error" : (["UNDO", "DELETE"].includes(item.category) ? "warning" : "info"), position: "top-right", duration: rb ? 10000 : 5000 })
    }
  } catch {} finally {
    fetching = false
    if (pendingFetch) { const nf = pendingFullReload; pendingFetch = false; pendingFullReload = false; void fetchNotifications(false, nf) }
  }
}

onMounted(() => {
  if (!getToken()) return
  void fetchNotifications(true)
  unsubscribeRealtime = subscribeDataChanges((e: DataChangeEvent) => void fetchNotifications(false, e.kind === "rollback"))
})
onBeforeUnmount(() => { unsubscribeRealtime?.(); unsubscribeRealtime = undefined })
</script>

<template>
  <div class="notify">
    <el-popover placement="bottom" :width="380" trigger="click" @show="unreadCount = 0">
      <template #reference>
        <el-badge :value="unreadCount" :max="99" :hidden="unreadCount === 0">
          <el-tooltip effect="dark" content="实时变更通知" placement="bottom"><el-icon :size="20"><Bell /></el-icon></el-tooltip>
        </el-badge>
      </template>
      <template #default>
        <el-tabs v-model="activeName" class="demo-tabs" stretch>
          <el-tab-pane v-for="(item, index) in data" :key="index" :name="item.name">
            <template #label>{{ item.name }} <el-badge :value="item.list.length" :max="99" :type="item.type" :hidden="item.list.length === 0" /></template>
            <el-scrollbar height="400px"><List :data="item.list" /></el-scrollbar>
          </el-tab-pane>
        </el-tabs>
        <div class="notify-history">
          <el-button link @click="unreadCount = 0">全部已读</el-button>
          <el-button link type="primary" @click="router?.push('/logs/system')">查看系统操作日志</el-button>
        </div>
      </template>
    </el-popover>
  </div>
</template>

<style lang="scss" scoped>
.notify-history { display: flex; justify-content: space-between; padding-top: 12px; border-top: 1px solid var(--el-border-color); }
</style>
