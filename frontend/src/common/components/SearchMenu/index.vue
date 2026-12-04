<script lang="ts" setup>
import type { RouteRecordNameGeneric, RouteRecordRaw } from "vue-router"
import { useDevice } from "@@/composables/useDevice"
import { isExternal } from "@@/utils/validate"
import { Search } from "@element-plus/icons-vue"
import { usePermissionStore } from "@/pinia/stores/permission"
import { useUserStore } from "@/pinia/stores/user"

const visible = ref(false), keyword = ref(""), activeRouteName = ref<RouteRecordNameGeneric | undefined>()
const result = shallowRef<RouteRecordRaw[]>([])
const inputRef = useTemplateRef("inputRef")
const router = useRouter(), { isMobile } = useDevice(), userStore = useUserStore()
let timer: ReturnType<typeof setTimeout> | undefined

const okRole = (r: RouteRecordRaw) => !r.meta?.hidden && (!(r.meta?.roles as string[] | undefined)?.length || (r.meta!.roles as string[]).some(x => userStore.roles.includes(x)))
const flat = (arr: RouteRecordRaw[]): RouteRecordRaw[] => arr.flatMap(i => (okRole(i) ? [i, ...(i.children ? flat(i.children) : [])] : []))

function handleSearch() {
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    const k = keyword.value.toLowerCase().trim()
    result.value = k ? flat(usePermissionStore().routes).filter(m => m.meta?.title?.toLowerCase().includes(k)) : []
    activeRouteName.value = result.value[0]?.name
  }, 200)
}
const close = () => { visible.value = false; setTimeout(() => { keyword.value = ""; result.value = [] }, 200) }
function enter() {
  const t = result.value.find(m => m.name === activeRouteName.value)
  if (t) { isExternal(t.path) ? window.open(t.path, "_blank", "noopener,noreferrer") : t.name && router.push({ name: t.name }); close() }
}
function move(d: number) {
  if (!result.value.length) return
  const idx = result.value.findIndex(m => m.name === activeRouteName.value)
  activeRouteName.value = result.value[(idx < 0 ? 0 : idx + d + result.value.length) % result.value.length].name
}
</script>

<template>
  <div>
    <el-tooltip effect="dark" content="搜索菜单" placement="bottom"><el-icon style="font-size:20px" @click="visible = true"><Search /></el-icon></el-tooltip>
    <el-dialog v-model="visible" :width="isMobile ? '80vw' : '40vw'" top="5vh" :show-close="false" append-to-body @opened="inputRef?.focus()" @closed="close" @keydown.up.prevent="move(-1)" @keydown.down.prevent="move(1)" @keydown.enter.prevent="enter">
      <el-input ref="inputRef" v-model="keyword" placeholder="搜索菜单" size="large" clearable @input="handleSearch"><template #prefix><el-icon><Search /></el-icon></template></el-input>
      <el-empty v-if="!result.length" description="暂无搜索结果" :image-size="100" />
      <el-scrollbar v-else max-height="40vh" style="margin-top:16px">
        <div v-for="item in result" :key="String(item.name || item.path)" class="search-result-item" :class="{ active: item.name === activeRouteName }" @mouseenter="activeRouteName = item.name" @click="enter">
          <component v-if="item.meta?.elIcon" :is="item.meta.elIcon" class="el-icon" /><span>{{ item.meta?.title }}</span>
        </div>
      </el-scrollbar>
      <template #footer><div class="search-footer"><span v-if="!isMobile">Enter 确认 · ↑↓ 切换 · Esc 关闭</span><span>共 {{ result.length }} 项</span></div></template>
    </el-dialog>
  </div>
</template>

<style lang="scss" scoped>
.search-result-item { display: flex; align-items: center; gap: 12px; height: 48px; padding: 0 14px; margin-bottom: 8px; border: 1px solid var(--el-border-color); border-radius: 4px; cursor: pointer; &.active { background: var(--el-color-primary); color: #fff; } }
.search-footer { display: flex; justify-content: space-between; font-size: 13px; color: var(--el-text-color-secondary); }
</style>
