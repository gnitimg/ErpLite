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

const LOGIN_PATH = "/login"

const REGISTER_PATH = "/register"

let authInitialized: boolean | null = null

async function checkInitialized(): Promise<boolean> {
  if (authInitialized !== null) return authInitialized
  try {
    const response = await fetch("/api/v1/auth/status")
    const payload = await response.json()
    authInitialized = Boolean(payload?.data?.initialized)
  } catch {
    authInitialized = true
  }
  return authInitialized
}

export function registerNavigationGuard(router: Router) {
  // 全局前置守卫
  router.beforeEach(async (to, _from) => {
    NProgress.start()
    const userStore = useUserStore()
    const permissionStore = usePermissionStore()
    // 用户表为空（系统未初始化）时，先展示注册页面，第一个注册用户成为管理员
    if (!getToken() && to.path !== REGISTER_PATH) {
      const initialized = await checkInitialized()
      if (!initialized) return REGISTER_PATH
    }
    // 如果没有登录
    if (!getToken()) {
      // 如果在免登录的白名单中，则直接进入
      if (isWhiteList(to)) return true
      // 其他没有访问权限的页面将被重定向到登录页面
      return `${LOGIN_PATH}?redirect=${encodeURIComponent(to.fullPath)}`
    }
    // 如果已经登录，并准备进入 Login 页面，则重定向到主页
    if (to.path === LOGIN_PATH || to.path === REGISTER_PATH) return "/"
    // 如果用户已经获得其权限信息
    if (userStore.isGotUserInfo) {
      // 强制改密期间禁止离开主页（允许返回登录页登出）
      if (userStore.mustChangePassword && to.path !== DASHBOARD_PATH && to.path !== LOGIN_PATH) {
        return { path: DASHBOARD_PATH, replace: true }
      }
      const requiredRoles = to.meta?.roles as string[] | undefined
      if (requiredRoles?.length && !requiredRoles.some(role => userStore.roles.includes(role))) {
        return { path: "/403", replace: true }
      }
      return true
    }
    // 否则要重新获取权限信息
    try {
      await userStore.getInfo()
      // 首次登录强制改密：未改密前禁止导航到主页以外的任何页面，对话框持续拦截。
      if (userStore.mustChangePassword && to.path !== DASHBOARD_PATH) {
        return { path: DASHBOARD_PATH, replace: true }
      }
      const requiredRoles = to.meta?.roles as string[] | undefined
      if (requiredRoles?.length && !requiredRoles.some(role => userStore.roles.includes(role))) {
        return { path: "/403", replace: true }
      }
      // 注意：角色和权限必须是数组！ 例如: ["admin"] 或 ["permission:page-level"]
      const { roles, permissions } = userStore
      // 生成可访问的 Routes
      routerConfig.dynamic ? permissionStore.setRoutes({ roles, permissions }) : permissionStore.setAllRoutes()
      // 将 "有访问权限的动态路由" 添加到 Router 中
      permissionStore.addRoutes.forEach(route => router.addRoute(route))
      // 设置 replace: true, 因此导航将不会留下历史记录
      return { ...to, replace: true }
    } catch (error) {
      // 过程中发生任何错误，都直接重置 Token，并重定向到登录页面
      userStore.resetToken()
      ElMessage.error((error as Error).message || "路由守卫发生错误")
      return LOGIN_PATH
    }
  })

  // 全局后置钩子
  router.afterEach((to) => {
    setRouteChange(to)
    setTitle(to.meta.title)
    NProgress.done()
  })
}
