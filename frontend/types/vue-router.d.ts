import type * as ElementPlusIconsVue from "@element-plus/icons-vue"
import "vue-router"

export {}

type ElementPlusIconsName = keyof typeof ElementPlusIconsVue

declare module "vue-router" {
  interface RouteMeta {
    title?: string
    elIcon?: ElementPlusIconsName
    hidden?: boolean
    roles?: string[]
    permissions?: string[]
    breadcrumb?: boolean
    affix?: boolean
    alwaysShow?: boolean
    activeMenu?: string
    keepAlive?: boolean
  }
}
