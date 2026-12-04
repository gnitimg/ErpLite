<script lang="ts" setup>
import type { RouteRecordRaw } from "vue-router"
import { useDevice } from "@@/composables/useDevice"
import { useLayoutMode } from "@@/composables/useLayoutMode"
import { getCssVar } from "@@/utils/css"
import { useAppStore } from "@/pinia/stores/app"
import { usePermissionStore } from "@/pinia/stores/permission"
import { useSettingsStore } from "@/pinia/stores/settings"
import { useUserStore } from "@/pinia/stores/user"
import { Logo } from "../index"
import Item from "./Item.vue"

const { isMobile } = useDevice(), { isLeft, isTop } = useLayoutMode(), route = useRoute()
const appStore = useAppStore(), permissionStore = usePermissionStore(), userStore = useUserStore(), settingsStore = useSettingsStore()
const activeMenu = computed(() => route.meta.activeMenu || route.path)
const defaultRootOrder = ["/", "/lite-orders", "/lite-purchase", "/lite-production", "/lite-stock-documents", "/lite-inventory", "/lite-settings"]
const orderBy = (routes: RouteRecordRaw[], order: string[]) => {
  const pos = new Map(order.map((p, i) => [p, i]))
  return [...routes].sort((a, b) => (pos.get(a.path) ?? Number.MAX_SAFE_INTEGER) - (pos.get(b.path) ?? Number.MAX_SAFE_INTEGER))
}
const noHiddenRoutes = computed(() => {
  const cfg = userStore.navigationConfig
  const visible = permissionStore.routes.filter(i => !i.meta?.hidden && (["/", "/lite-settings"].includes(i.path) || !cfg.hidden_roots.includes(i.path)))
  return orderBy(visible, cfg.root_order.length ? cfg.root_order : defaultRootOrder).map((r) => {
    const co = cfg.child_order[r.path] || []
    return r.children?.length && co.length ? { ...r, children: orderBy(r.children, co) } : r
  })
})
const isCollapse = computed(() => !appStore.sidebar.opened)
const isLogo = computed(() => isLeft.value && settingsStore.showLogo)
const backgroundColor = computed(() => (isLeft.value ? getCssVar("--v3-sidebar-menu-bg-color") : undefined))
const textColor = computed(() => (isLeft.value ? getCssVar("--v3-sidebar-menu-text-color") : undefined))
const activeTextColor = computed(() => (isLeft.value ? getCssVar("--v3-sidebar-menu-active-text-color") : undefined))
const menuH = computed(() => !isTop.value ? "var(--v3-sidebar-menu-item-height)" : "var(--v3-navigationbar-height)")
const hoverBg = computed(() => !isTop.value ? "var(--v3-sidebar-menu-hover-bg-color)" : "transparent")
const tipW = computed(() => !isTop.value ? "2px" : "0px")
</script>

<template>
  <div :class="{ 'has-logo': isLogo }">
    <Logo v-if="isLogo" :collapse="isCollapse" />
    <el-scrollbar wrap-class="scrollbar-wrapper">
      <el-menu :default-active="activeMenu" :collapse="isCollapse && !isTop" :background-color="backgroundColor" :text-color="textColor" :active-text-color="activeTextColor" :collapse-transition="false" :mode="isTop && !isMobile ? 'horizontal' : 'vertical'" :unique-opened="!isTop">
        <Item v-for="r in noHiddenRoutes" :key="r.path" :item="r" :base-path="r.path" />
      </el-menu>
    </el-scrollbar>
  </div>
</template>

<style lang="scss" scoped>
%tip-line { &::before { content: ""; position: absolute; top: 0; left: 0; width: v-bind(tipW); height: 100%; background: var(--v3-sidebar-menu-tip-line-bg-color); } }
.has-logo .el-scrollbar { height: calc(100% - var(--v3-header-height)); }
.el-scrollbar { height: 100%; :deep(.scrollbar-wrapper) { overflow-x: hidden; } :deep(.el-scrollbar__bar.is-horizontal) { display: none; } }
.el-menu { user-select: none; border: none; width: 100%; }
.el-menu--horizontal { height: v-bind(menuH); }
:deep(.el-menu-item), :deep(.el-sub-menu__title), :deep(.el-sub-menu .el-menu-item), :deep(.el-menu--horizontal .el-menu-item) {
  height: v-bind(menuH); line-height: v-bind(menuH); &.is-active, &:hover { background-color: v-bind(hoverBg); }
}
:deep(.el-sub-menu.is-active > .el-sub-menu__title) { color: v-bind(activeTextColor); }
:deep(.el-menu-item.is-active) { @extend %tip-line; }
.el-menu--collapse :deep(.el-sub-menu.is-active .el-sub-menu__title) { @extend %tip-line; background-color: v-bind(hoverBg); }
</style>
