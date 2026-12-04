import type { ThemeName } from "@@/composables/useTheme"
import type { SidebarClosed, SidebarOpened } from "@@/constants/app-key"
import type { LayoutsConfig } from "@/layouts/config"
import type { TagView } from "@/pinia/stores/tags-view"
import { CacheKey } from "@@/constants/cache-key"

export const getToken = () => localStorage.getItem(CacheKey.TOKEN)
export const setToken = (t: string) => localStorage.setItem(CacheKey.TOKEN, t)
export const removeToken = () => localStorage.removeItem(CacheKey.TOKEN)
export const getLayoutsConfig = () => { const j = localStorage.getItem(CacheKey.CONFIG_LAYOUT); return j ? (JSON.parse(j) as LayoutsConfig) : null }
export const setLayoutsConfig = (s: LayoutsConfig) => localStorage.setItem(CacheKey.CONFIG_LAYOUT, JSON.stringify(s))
export const removeLayoutsConfig = () => localStorage.removeItem(CacheKey.CONFIG_LAYOUT)
export const getSidebarStatus = () => localStorage.getItem(CacheKey.SIDEBAR_STATUS)
export const setSidebarStatus = (s: SidebarOpened | SidebarClosed) => localStorage.setItem(CacheKey.SIDEBAR_STATUS, s)
export const getActiveThemeName = () => localStorage.getItem(CacheKey.ACTIVE_THEME_NAME) as ThemeName | null
export const setActiveThemeName = (t: ThemeName) => localStorage.setItem(CacheKey.ACTIVE_THEME_NAME, t)
export const getVisitedViews = () => JSON.parse(localStorage.getItem(CacheKey.VISITED_VIEWS) ?? "[]") as TagView[]
export const setVisitedViews = (views: TagView[]) => {
  views.forEach((v) => { delete v.matched; delete v.redirectedFrom })
  localStorage.setItem(CacheKey.VISITED_VIEWS, JSON.stringify(views))
}
export const getCachedViews = () => JSON.parse(localStorage.getItem(CacheKey.CACHED_VIEWS) ?? "[]") as string[]
export const setCachedViews = (views: string[]) => localStorage.setItem(CacheKey.CACHED_VIEWS, JSON.stringify(views))
