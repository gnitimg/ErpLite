<script lang="ts" setup>
import type { RouteRecordRaw } from "vue-router"
import { isExternal, resolveRoutePath } from "@@/utils/validate"
import Link from "./Link.vue"

const { item, basePath = "" } = defineProps<{ item: RouteRecordRaw; basePath?: string }>()
const showingChildren = computed(() => item.children?.filter(c => !c.meta?.hidden) ?? [])
const onlyChild = computed(() => showingChildren.value.length > 1 ? null : showingChildren.value.length === 1 ? showingChildren.value[0] : { ...item, path: "" })
const resolvePath = (p: string) => isExternal(p) ? p : isExternal(basePath) ? basePath : resolveRoutePath(basePath, p)
</script>

<template>
  <template v-if="!item.meta?.alwaysShow && onlyChild && !onlyChild.children">
    <Link v-if="onlyChild.meta" :to="resolvePath(onlyChild.path)">
      <el-menu-item :index="resolvePath(onlyChild.path)">
        <component v-if="onlyChild.meta.elIcon" :is="onlyChild.meta.elIcon" class="el-icon" />
        <template v-if="onlyChild.meta.title" #title><span class="title">{{ onlyChild.meta.title }}</span></template>
      </el-menu-item>
    </Link>
  </template>
  <el-sub-menu v-else :index="resolvePath(item.path)" teleported>
    <template #title>
      <component v-if="item.meta?.elIcon" :is="item.meta.elIcon" class="el-icon" />
      <span v-if="item.meta?.title" class="title">{{ item.meta.title }}</span>
    </template>
    <template v-if="item.children">
      <Item v-for="c in showingChildren" :key="c.path" :item="c" :base-path="resolvePath(c.path)" />
    </template>
  </el-sub-menu>
</template>

<style lang="scss" scoped>
@import "@@/assets/styles/mixins.scss";
.el-icon { width: 1em !important; margin-right: 12px !important; font-size: 18px; }
.title { @extend %ellipsis; }
</style>
