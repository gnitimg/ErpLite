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

type TabName = "全部变更" | "回退/撤回/删除"

interface RealtimeNotificationRecord {
  id: number
  username: string
  actor: string
  action: string
  category: "ROLLBACK" | "UNDO" | "DELETE" | "ADD" | "UPDATE"
  verb: string
  level: "primary" | "success" | "info" | "warning" | "danger"
  summary: string
  message: string
  created_at: string | null
}

interface NotificationFeedResponse {
  epoch: number
  latest_id: number
  items: RealtimeNotificationRecord[]
}

const badgeMax = 99
const popoverWidth = 380
const activeName = ref<TabName>("全部变更")
const unreadCount = ref(0)
const records = ref<RealtimeNotificationRecord[]>([])
const router = getCurrentInstance()?.appContext.config.globalProperties.$router

const seenIds = new Set<number>()
let latestId = 0
let unsubscribeRealtime: (() => void) | undefined
let fetching = false
let pendingFetch = false
let pendingFullReload = false

function toNotifyItem(row: RealtimeNotificationRecord): NotifyItem {
  return {
    title: `${row.actor} ${row.verb}「${row.action}」`,
    datetime: formatTime(row.created_at || undefined),
    description: `${row.summary ? `${row.summary}，` : ""}请及时检查`,
    status: row.level,
    extra: row.category === "ROLLBACK" ? "全局回退" : row.verb
  }
}

const allItems = computed<NotifyItem[]>(() => [
  ...records.value.map(toNotifyItem),
  ...notifyData,
  ...messageData,
  ...todoData
])

const criticalItems = computed<NotifyItem[]>(() =>
  records.value
    .filter(item => item.category === "ROLLBACK" || item.category === "UNDO" || item.category === "DELETE")
    .map(toNotifyItem)
)

const data = computed(() => [
  {
    name: "全部变更" as TabName,
    type: "primary" as const,
    list: allItems.value
  },
  {
    name: "回退/撤回/删除" as TabName,
    type: "danger" as const,
    list: criticalItems.value
  }
])

function popupForRecord(item: RealtimeNotificationRecord) {
  const isRollback = item.category === "ROLLBACK"
  const isCritical = item.category === "UNDO" || item.category === "DELETE"
  ElNotification({
    title: isRollback ? "全局数据回退提醒" : "实时数据变更提醒",
    message: `${item.message}，请及时检查`,
    type: isRollback ? "error" : (isCritical ? "warning" : "info"),
    position: "top-right",
    duration: isRollback ? 10000 : 5000
  })
}

async function fetchNotifications(initial: boolean, fullReload = false) {
  if (!getToken()) return
  if (fetching) {
    pendingFetch = true
    pendingFullReload = pendingFullReload || fullReload
    return
  }
  fetching = true
  try {
    const query = (initial || fullReload || latestId <= 0)
      ? "/api/notifications?limit=30"
      : `/api/notifications?after_id=${latestId}&limit=30`
    const res = await api<NotificationFeedResponse>(query)
    syncDataEpoch(res.epoch)
    latestId = Math.max(latestId, Number(res.latest_id || 0))
    const incoming = Array.isArray(res.items) ? res.items : []
    if (initial) {
      records.value = incoming.slice(0, 100)
      seenIds.clear()
      for (const item of records.value) {
        seenIds.add(item.id)
        if (item.id > latestId) latestId = item.id
      }
      return
    }
    const fresh = incoming
      .filter(item => !seenIds.has(item.id))
      .sort((a, b) => a.id - b.id)
    for (const item of fresh) {
      seenIds.add(item.id)
      if (item.id > latestId) latestId = item.id
      records.value = [item, ...records.value].slice(0, 100)
      unreadCount.value += 1
      popupForRecord(item)
    }
  } catch {
    // 后台通知拉取失败时静默忽略，等待下次事件再同步
  } finally {
    fetching = false
    if (pendingFetch) {
      const nextFull = pendingFullReload
      pendingFetch = false
      pendingFullReload = false
      void fetchNotifications(false, nextFull)
    }
  }
}

function handleRealtimeEvent(event: DataChangeEvent) {
  void fetchNotifications(false, event.kind === "rollback")
}

function markAllRead() {
  unreadCount.value = 0
}

function handleHistory() {
  if (router) {
    void router.push("/logs/system")
  }
}

onMounted(() => {
  if (!getToken()) return
  void fetchNotifications(true)
  unsubscribeRealtime = subscribeDataChanges(handleRealtimeEvent)
})

onBeforeUnmount(() => {
  unsubscribeRealtime?.()
  unsubscribeRealtime = undefined
})
</script>

<template>
  <div class="notify">
    <el-popover placement="bottom" :width="popoverWidth" trigger="click" @show="markAllRead">
      <template #reference>
        <el-badge :value="unreadCount" :max="badgeMax" :hidden="unreadCount === 0">
          <el-tooltip effect="dark" content="实时变更通知" placement="bottom">
            <el-icon :size="20">
              <Bell />
            </el-icon>
          </el-tooltip>
        </el-badge>
      </template>
      <template #default>
        <el-tabs v-model="activeName" class="demo-tabs" stretch>
          <el-tab-pane v-for="(item, index) in data" :key="index" :name="item.name">
            <template #label>
              {{ item.name }}
              <el-badge :value="item.list.length" :max="badgeMax" :type="item.type" :hidden="item.list.length === 0" />
            </template>
            <el-scrollbar height="400px">
              <List :data="item.list" />
            </el-scrollbar>
          </el-tab-pane>
        </el-tabs>
        <div class="notify-history">
          <el-button link @click="markAllRead">
            全部已读
          </el-button>
          <el-button link type="primary" @click="handleHistory">
            查看系统操作日志
          </el-button>
        </div>
      </template>
    </el-popover>
  </div>
</template>

<style lang="scss" scoped>
.notify-history {
  display: flex;
  justify-content: space-between;
  padding-top: 12px;
  border-top: 1px solid var(--el-border-color);
}
</style>
