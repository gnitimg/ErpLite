<script lang="ts" setup>
import type { RouteLocationMatched } from "vue-router"
import { useRouteListener } from "@@/composables/useRouteListener"
import { REDIRECT_PATH } from "@/router/config"

const route = useRoute(), router = useRouter()
const breadcrumbs = ref<RouteLocationMatched[]>([])
useRouteListener().listenerRouteChange((r) => {
  if (!r.path.startsWith(`${REDIRECT_PATH}/`)) breadcrumbs.value = route.matched.filter(i => i.meta?.title && i.meta?.breadcrumb !== false)
}, true)
const handleLink = ({ redirect, path }: RouteLocationMatched) => router.push(redirect ? (redirect as string) : path.replace(/:([A-Za-z0-9_]+)(\(.*\))?/g, (_m, k) => String(route.params[k] ?? "")))
</script>

<template>
  <el-breadcrumb>
    <el-breadcrumb-item v-for="(item, index) in breadcrumbs" :key="item.path">
      <span v-if="item.redirect === 'noRedirect' || index === breadcrumbs.length - 1" class="no-redirect">{{ item.meta.title }}</span>
      <a v-else @click.prevent="handleLink(item)">{{ item.meta.title }}</a>
    </el-breadcrumb-item>
  </el-breadcrumb>
</template>

<style lang="scss" scoped>
.el-breadcrumb { display: flex; align-items: center; .no-redirect { color: var(--el-text-color-placeholder); } a { font-weight: normal; } }
</style>
