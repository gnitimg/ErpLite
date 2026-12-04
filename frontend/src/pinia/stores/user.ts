import { changePasswordApi, getCurrentUserApi } from "@/pages/erp/api"
import { setToken as _setToken, getToken, removeToken } from "@@/utils/local-storage"
import { pinia } from "@/pinia"
import { resetRouter, router } from "@/router"
import { useSettingsStore } from "./settings"
import { useTagsViewStore } from "./tags-view"

export interface NavigationConfig { root_order: string[]; hidden_roots: string[]; child_order: Record<string, string[]> }
const emptyNav = (): NavigationConfig => ({ root_order: [], hidden_roots: [], child_order: {} })
const retiredRoots = new Set(["/lite-finance", "/lite-catalog"])
const uniq = (paths: string[]) => [...new Set(paths)]

function normalizeNav(value?: Partial<NavigationConfig> | null): NavigationConfig {
  const s = { ...emptyNav(), ...(value || {}) }
  const childOrder = Object.fromEntries(Object.entries(s.child_order || {}).map(([k, p]) => [k, uniq([...(p || [])])]))
  delete childOrder["/lite-finance"]; delete childOrder["/lite-catalog"]
  return { root_order: uniq(s.root_order || []).filter(p => !retiredRoots.has(p)), hidden_roots: uniq(s.hidden_roots || []).filter(p => !retiredRoots.has(p)), child_order: childOrder }
}

export const useUserStore = defineStore("user", () => {
  const token = ref<string>(getToken() || ""), roles = ref<string[]>([]), permissions = ref<string[]>([]), username = ref<string>("")
  const navigationConfig = ref<NavigationConfig>(emptyNav()), mustChangePassword = ref(false), isGotUserInfo = ref(false)
  const tagsViewStore = useTagsViewStore(), settingsStore = useSettingsStore()

  const setToken = (v: string) => { _setToken(v); token.value = v }
  const getInfo = async () => {
    const { data } = await getCurrentUserApi()
    username.value = data.username; roles.value = data.roles ?? []; permissions.value = data.permissions ?? []
    mustChangePassword.value = Boolean(data.must_change_password)
    navigationConfig.value = normalizeNav(data.navigation_config)
    isGotUserInfo.value = true
  }
  const changePassword = async (old_password: string, new_password: string) => {
    const res = await changePasswordApi({ old_password, new_password })
    if (res?.data?.token) setToken(res.data.token)
    mustChangePassword.value = false
  }
  const changeUser = (value: string) => { setToken(`token-${value}`); location.reload() }
  const setNavigationConfig = (value: NavigationConfig) => { navigationConfig.value = normalizeNav(value) }
  const resetToken = () => {
    removeToken(); token.value = ""; roles.value = []; permissions.value = []
    mustChangePassword.value = false; navigationConfig.value = emptyNav(); isGotUserInfo.value = false
  }
  const logout = () => {
    resetToken(); resetRouter()
    if (!settingsStore.cacheTagsView) { tagsViewStore.delAllVisitedViews(); tagsViewStore.delAllCachedViews() }
    router.replace("/login")
  }
  return { token, roles, permissions, username, navigationConfig, mustChangePassword, isGotUserInfo, setToken, getInfo, changePassword, changeUser, setNavigationConfig, logout, resetToken }
})

export function useUserStoreOutside() { return useUserStore(pinia) }
