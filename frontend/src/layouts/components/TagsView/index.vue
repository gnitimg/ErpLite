<script lang="ts" setup>
import type { RouteLocationNormalizedGeneric, RouteRecordRaw } from "vue-router"
import type { TagView } from "@/pinia/stores/tags-view"
import { useRouteListener } from "@@/composables/useRouteListener"
import { resolveRoutePath } from "@@/utils/validate"
import { Close } from "@element-plus/icons-vue"
import { usePermissionStore } from "@/pinia/stores/permission"
import { useTagsViewStore } from "@/pinia/stores/tags-view"
import { DASHBOARD_PATH, REDIRECT_PATH } from "@/router/config"

const router = useRouter()
const route = useRoute()
const tagsViewStore = useTagsViewStore()
const permissionStore = usePermissionStore()
const { listenerRouteChange } = useRouteListener()
const visible = ref(false)
const top = ref(0)
const left = ref(0)
const selectedTag = ref<TagView>({})
const isActive = (t: TagView) => t.path === route.path
const isAffix = (t: TagView) => t.meta?.affix

function filterAffixTags(routes: RouteRecordRaw[], basePath = "/") {
  const tags: TagView[] = []
  for (const r of routes) {
    if (isAffix(r)) {
      const p = resolveRoutePath(basePath, r.path)
      tags.push({ fullPath: p, path: p, name: r.name, meta: { ...r.meta } })
    }
    if (r.children) tags.push(...filterAffixTags(r.children, r.path))
  }
  return tags
}

const affixTags = filterAffixTags(permissionStore.routes)
for (const tag of affixTags) tag.name && tagsViewStore.addVisitedView(tag)

function toLastView(visited: TagView[], view: TagView) {
  const fullPath = visited.slice(-1)[0]?.fullPath
  if (fullPath !== undefined) router.push(fullPath)
  else if (view.path === DASHBOARD_PATH) router.push({ path: `${REDIRECT_PATH}${view.path}`, query: view.query })
  else router.push("/")
}
function refreshSelectedTag(v: TagView) {
  tagsViewStore.delCachedView(v)
  router.replace({ path: `${REDIRECT_PATH}${v.path}`, query: v.query })
}
function closeSelectedTag(v: TagView) {
  tagsViewStore.delVisitedView(v)
  tagsViewStore.delCachedView(v)
  isActive(v) && toLastView(tagsViewStore.visitedViews, v)
}
function closeOthersTags() {
  const fp = selectedTag.value.fullPath
  if (fp !== route.path && fp !== undefined) router.push(fp)
  tagsViewStore.delOthersVisitedViews(selectedTag.value)
  tagsViewStore.delOthersCachedViews(selectedTag.value)
}
function closeAllTags(v: TagView) {
  tagsViewStore.delAllVisitedViews()
  tagsViewStore.delAllCachedViews()
  if (!affixTags.some(t => t.path === route.path)) toLastView(tagsViewStore.visitedViews, v)
}
function openMenu(tag: TagView, e: MouseEvent) {
  left.value = Math.min(e.clientX + 10, document.body.offsetWidth - 100)
  top.value = e.clientY
  visible.value = true
  selectedTag.value = tag
}
const closeMenu = () => { visible.value = false }
watch(visible, v => (v ? document.body.addEventListener : document.body.removeEventListener)("click", closeMenu))
listenerRouteChange((r: RouteLocationNormalizedGeneric) => {
  if (r.name) { tagsViewStore.addVisitedView(r); tagsViewStore.addCachedView(r) }
}, true)
</script>

<template>
  <div class="tags-view-container">
    <div class="tags-view-wrapper">
      <router-link
        v-for="tag in tagsViewStore.visitedViews"
        :key="tag.path"
        :class="{ active: isActive(tag) }"
        class="tags-view-item"
        draggable="false"
        :to="{ path: tag.path, query: tag.query }"
        @click.middle="!isAffix(tag) && closeSelectedTag(tag)"
        @contextmenu.prevent="openMenu(tag, $event)"
      >
        {{ tag.meta?.title }}
        <el-icon v-if="!isAffix(tag)" :size="12" @click.prevent.stop="closeSelectedTag(tag)"><Close /></el-icon>
      </router-link>
    </div>
    <ul v-show="visible" class="contextmenu" :style="{ left: `${left}px`, top: `${top}px` }">
      <li @click="refreshSelectedTag(selectedTag)">刷新</li>
      <li v-if="!isAffix(selectedTag)" @click="closeSelectedTag(selectedTag)">关闭</li>
      <li @click="closeOthersTags">关闭其它</li>
      <li @click="closeAllTags(selectedTag)">关闭所有</li>
    </ul>
  </div>
</template>

<style lang="scss" scoped>
.tags-view-container {
  height: var(--v3-tagsview-height); width: 100%; color: var(--v3-tagsview-text-color); overflow: hidden;
  .tags-view-wrapper { display: flex; align-items: center; height: 100%; overflow-x: auto; overflow-y: hidden; white-space: nowrap; scrollbar-width: none; &::-webkit-scrollbar { display: none; } }
  .tags-view-item {
    display: inline-flex; align-items: center; flex-shrink: 0; cursor: pointer; height: 26px; padding: 0 8px; font-size: 12px; margin-left: 5px;
    border: 1px solid var(--v3-tagsview-tag-border-color); border-radius: var(--v3-tagsview-tag-border-radius); background: var(--v3-tagsview-tag-bg-color);
    &:last-of-type { margin-right: 5px; }
    &.active { background: var(--v3-tagsview-tag-active-bg-color); color: var(--v3-tagsview-tag-active-text-color); border-color: var(--v3-tagsview-tag-active-border-color); }
    .el-icon { margin-left: 5px; border-radius: 50%; &:hover { background: var(--v3-tagsview-tag-icon-hover-bg-color); color: var(--v3-tagsview-tag-icon-hover-color); } }
  }
  .contextmenu {
    margin: 0; z-index: 3000; position: fixed; list-style: none; padding: 5px 0; border-radius: 4px; font-size: 12px;
    color: var(--v3-tagsview-contextmenu-text-color); background: var(--v3-tagsview-contextmenu-bg-color); box-shadow: var(--v3-tagsview-contextmenu-box-shadow);
    li { padding: 7px 16px; cursor: pointer; &:hover { color: var(--v3-tagsview-contextmenu-hover-text-color); background: var(--v3-tagsview-contextmenu-hover-bg-color); } }
  }
}
</style>
