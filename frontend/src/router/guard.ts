import type { Router } from "vue-router"
import { setRouteChange } from "@@/composables/useRouteListener"
import { useTitle } from "@@/composables/useTitle"
import { getToken } from "@@/utils/local-storage"
import NProgress from "nprogress"
import { usePermissionStore } from "@/pinia/stores/permission"
import { useUserStore } from "@/pinia/stores/user"
import { DASHBOARD_PATH, routerConfig } from "@/router/config"
import { isWhiteList } from "@/router/whitelist"

NProgress.configure({ showSpinner: false })
const { setTitle } = useTitle()
let authInitialized: boolean | null = null

async function checkInitialized() {
  if (authInitialized !== null) return authInitialized
  try { authInitialized = Boolean((await (await fetch("/api/v1/auth/status")).json())?.data?.initialized) } catch { authInitialized = true }
  return authInitialized
}

export function registerNavigationGuard(router: Router) {
  router.beforeEach(async (to) => {
    NProgress.start()
    const userStore = useUserStore(), permissionStore = usePermissionStore()
    if (!getToken() && to.path !== "/register" && !(await checkInitialized())) return "/register"
    if (!getToken()) return isWhiteList(to) ? true : `/login?redirect=${encodeURIComponent(to.fullPath)}`
    if (to.path === "/login" || to.path === "/register") return "/"
    const checkAccess = () => {
      if (userStore.mustChangePassword && to.path !== DASHBOARD_PATH && to.path !== "/login") return { path: DASHBOARD_PATH, replace: true }
      const req = to.meta?.roles as string[] | undefined
      if (req?.length && !req.some(r => userStore.roles.includes(r))) return { path: "/403", replace: true }
      return null
    }
    if (userStore.isGotUserInfo) return checkAccess() ?? true
    try {
      await userStore.getInfo()
      const blocked = checkAccess()
      if (blocked) return blocked
      routerConfig.dynamic ? permissionStore.setRoutes(userStore.roles, userStore.permissions) : permissionStore.setAllRoutes()
      permissionStore.addRoutes.forEach(r => router.addRoute(r))
      return { ...to, replace: true }
    } catch (error) {
      userStore.resetToken(); ElMessage.error((error as Error).message || "路由守卫发生错误"); return "/login"
    }
  })
  router.afterEach((to) => { setRouteChange(to); setTitle(to.meta.title); NProgress.done() })
}
