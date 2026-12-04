<script lang="ts" setup>
import { useDevice } from "@@/composables/useDevice"
import { useLayoutMode } from "@@/composables/useLayoutMode"
import { getCssVar, setCssVar } from "@@/utils/css"
import { useAppStore } from "@/pinia/stores/app"
import { useSettingsStore } from "@/pinia/stores/settings"
import { AppMain, Logo, NavigationBar, Sidebar, TagsView } from "./components"
import ChangePasswordDialog from "./components/ChangePasswordDialog/index.vue"
import { useResize } from "./composables/useResize"

useResize()
const { isMobile } = useDevice()
const { isLeft, isTop } = useLayoutMode()
const appStore = useAppStore()
const settingsStore = useSettingsStore()
const { showTagsView, fixedHeader, showLogo } = storeToRefs(settingsStore)
const modeClass = computed(() => (isLeft.value || isMobile.value ? "mode-left" : isTop.value ? "mode-top" : "mode-left-top"))
const layoutClasses = computed(() => [modeClass.value, {
  "hide-sidebar": !appStore.sidebar.opened,
  "open-sidebar": appStore.sidebar.opened,
  "without-animation": appStore.sidebar.withoutAnimation,
  "mobile": isMobile.value,
  "no-left": !isLeft.value
}])

const cssVarName = "--v3-tagsview-height"
const v3TagsviewHeight = getCssVar(cssVarName)
watchEffect(() => setCssVar(cssVarName, showTagsView.value ? v3TagsviewHeight : "0px"))
</script>

<template>
  <div>
    <div :class="layoutClasses" class="app-wrapper">
      <div v-if="isMobile && appStore.sidebar.opened" class="drawer-bg" @click="appStore.closeSidebar(false)" />
      <template v-if="modeClass === 'mode-left'">
        <Sidebar class="sidebar-container" />
        <div :class="{ 'has-tags-view': showTagsView }" class="main-container">
          <div :class="{ 'fixed-header': fixedHeader }" class="layout-header">
            <NavigationBar />
            <TagsView v-show="showTagsView" />
          </div>
          <AppMain class="app-main" />
        </div>
      </template>
      <template v-else>
        <div class="fixed-header layout-header top-hdr">
          <Logo v-if="showLogo && modeClass === 'mode-left-top'" :collapse="false" class="logo" />
          <div class="content">
            <div class="top-row">
              <Logo v-if="showLogo && modeClass === 'mode-top'" :collapse="false" class="logo" />
              <NavigationBar class="navigation-bar" />
            </div>
            <TagsView v-show="showTagsView" />
          </div>
        </div>
        <div :class="{ 'has-tags-view': showTagsView }" class="main-container">
          <Sidebar v-if="modeClass === 'mode-left-top'" class="sidebar-container" />
          <AppMain class="app-main" />
        </div>
      </template>
    </div>
    <ChangePasswordDialog />
  </div>
</template>

<style lang="scss" scoped>
@import "@@/assets/styles/mixins.scss";
$t: 0.35s;
.app-wrapper { @extend %clearfix; position: relative; width: 100%; }
.drawer-bg { background: rgba(0,0,0,.3); position: absolute; inset: 0; z-index: 2001; }
.layout-header { position: relative; z-index: 9; background: var(--v3-header-bg-color); box-shadow: var(--v3-header-box-shadow); border-bottom: var(--v3-header-border-bottom); }
.sidebar-container { transition: width $t; width: var(--v3-sidebar-width); height: 100%; position: fixed; inset: 0 auto 0 0; overflow: hidden; border-right: var(--v3-sidebar-border-right); }
.main-container { min-height: 100%; transition: margin-left $t; position: relative; }
.fixed-header { position: fixed !important; top: 0; right: 0; z-index: 9; transition: width $t; }
.app-main { min-height: calc(100vh - var(--v3-navigationbar-height)); position: relative; overflow: hidden; }
.mode-left {
  .sidebar-container { background: var(--v3-sidebar-menu-bg-color); z-index: 2002; }
  .main-container { margin-left: var(--v3-sidebar-width); }
  .fixed-header { width: calc(100% - var(--v3-sidebar-width)); }
  .fixed-header + .app-main { padding-top: var(--v3-navigationbar-height); height: 100vh; overflow: auto; }
  .has-tags-view { .app-main { min-height: calc(100vh - var(--v3-header-height)); } .fixed-header + .app-main { padding-top: var(--v3-header-height); } }
  &.hide-sidebar { .sidebar-container { width: var(--v3-sidebar-hide-width); } .main-container { margin-left: var(--v3-sidebar-hide-width); } .fixed-header { width: calc(100% - var(--v3-sidebar-hide-width)); } }
  &.mobile {
    .sidebar-container { transition: transform $t; width: var(--v3-sidebar-width); }
    .main-container { margin-left: 0; }
    .fixed-header { width: 100%; }
    &.open-sidebar { position: fixed; top: 0; }
    &.hide-sidebar .sidebar-container { pointer-events: none; transition-duration: .3s; transform: translate3d(calc(0px - var(--v3-sidebar-width)),0,0); }
    &.no-left .sidebar-container { background: var(--el-bg-color); }
  }
  &.without-animation { .sidebar-container, .main-container { transition: none; } }
}
.top-hdr { z-index: 1002; width: 100%; display: flex; .logo { flex: none; width: var(--v3-sidebar-width); } .content { flex: 1; overflow: hidden; } }
.mode-top { .top-row { display: flex; .navigation-bar { flex: 1; } } .app-main { padding-top: var(--v3-navigationbar-height); height: 100vh; overflow: auto; } .has-tags-view .app-main { padding-top: var(--v3-header-height); } }
.mode-left-top {
  .sidebar-container { background: var(--el-menu-bg-color); z-index: 1001; padding-top: var(--v3-navigationbar-height); }
  .app-main { transition: padding-left $t; padding: var(--v3-navigationbar-height) 0 0 var(--v3-sidebar-width); height: 100vh; overflow: auto; }
  &.hide-sidebar { .sidebar-container { width: var(--v3-sidebar-hide-width); } .app-main { padding-left: var(--v3-sidebar-hide-width); } }
  .has-tags-view { .sidebar-container, .app-main { padding-top: var(--v3-header-height); } }
}
</style>
