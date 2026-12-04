<script lang="ts" setup>
import { FullScreen } from "@element-plus/icons-vue"

const { element = "html", openTips = "全屏", exitTips = "退出全屏", content = false } = defineProps<{ element?: string; openTips?: string; exitTips?: string; content?: boolean }>()
const classList = document.body.classList
const isEnabled = typeof document !== "undefined" && Boolean(document.fullscreenEnabled)
const isFullscreen = ref(false), isLarge = ref(false)

function toggleFullscreen() {
  if (!isEnabled) return ElMessage.warning("您的浏览器无法工作")
  const dom = document.querySelector(element) || document.documentElement
  document.fullscreenElement ? void document.exitFullscreen() : void dom.requestFullscreen?.()
}
const onFsChange = () => { isFullscreen.value = Boolean(document.fullscreenElement); isFullscreen.value || classList.remove("content-large", "content-full") }
watchEffect(() => { if (!isEnabled) return; document.addEventListener("fullscreenchange", onFsChange); onWatcherCleanup(() => document.removeEventListener("fullscreenchange", onFsChange)) })
const toggleLarge = () => { isLarge.value = !isLarge.value; classList.toggle("content-large", isLarge.value) }
const enterFull = () => { isLarge.value && toggleLarge(); classList.add("content-full"); toggleFullscreen() }
</script>

<template>
  <div>
    <el-tooltip v-if="!content" effect="dark" :content="isFullscreen ? exitTips : openTips" placement="bottom"><el-icon class="icon-btn" @click="toggleFullscreen"><FullScreen /></el-icon></el-tooltip>
    <el-dropdown v-else :disabled="isFullscreen">
      <el-icon class="icon-btn"><FullScreen /></el-icon>
      <template #dropdown><el-dropdown-menu><el-dropdown-item @click="toggleLarge">{{ isLarge ? "内容区复原" : "内容区放大" }}</el-dropdown-item><el-dropdown-item @click="enterFull">内容区全屏</el-dropdown-item></el-dropdown-menu></template>
    </el-dropdown>
  </div>
</template>

<style lang="scss" scoped>.icon-btn { font-size: 20px; &:focus { outline: none; } }</style>
