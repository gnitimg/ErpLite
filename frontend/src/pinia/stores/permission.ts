import type { RouteRecordRaw } from "vue-router"
import { pinia } from "@/pinia"
import { constantRoutes, dynamicRoutes } from "@/router"

function hasPermission(roles: string[], permissions: string[], route: RouteRecordRaw): boolean {
  const reqRoles = route.meta?.roles as string[] | undefined
  if (reqRoles?.length && !reqRoles.some(r => roles.includes(r))) return false
  const reqPerms = route.meta?.permissions as string[] | undefined
  if (reqPerms?.length && !reqPerms.some(p => permissions.includes(p))) return false
  return true
}

function filterRoutes(list: RouteRecordRaw[], roles: string[], permissions: string[]): RouteRecordRaw[] {
  const res: RouteRecordRaw[] = []
  for (const route of list) {
    const copy: RouteRecordRaw = { ...route }
    if (!hasPermission(roles, permissions, copy)) continue
    if (copy.children?.length) copy.children = filterRoutes(copy.children, roles, permissions)
    res.push(copy)
  }
  return res
}

export const usePermissionStore = defineStore("permission", () => {
  const routes = ref<RouteRecordRaw[]>(constantRoutes)
  const addRoutes = ref<RouteRecordRaw[]>([])
  const setRoutes = (roles: string[] = [], permissions: string[] = []) => {
    const accessed = filterRoutes(dynamicRoutes, roles, permissions)
    addRoutes.value = accessed
    routes.value = [...filterRoutes(constantRoutes, roles, permissions), ...accessed]
  }
  const setAllRoutes = () => {
    addRoutes.value = dynamicRoutes
    routes.value = [...constantRoutes, ...dynamicRoutes]
  }
  return { routes, addRoutes, setRoutes, setAllRoutes }
})

export function usePermissionStoreOutside() {
  return usePermissionStore(pinia)
}
