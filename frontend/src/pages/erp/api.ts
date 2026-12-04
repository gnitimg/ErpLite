import { ElMessage, ElNotification } from "element-plus"
import { onActivated, onBeforeUnmount, onDeactivated, onMounted } from "vue"
import { backendErrorMessage } from "@/common/utils/api-error"
import { getToken, removeToken, setToken } from "@/common/utils/local-storage"

const clientId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`
const WRITE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"])
let currentDataEpoch: number | null = null

const redirectToLogin = () => {
  const base = import.meta.env.BASE_URL || "/"
  window.location.href = `${base.endsWith("/") ? base : `${base}/`}#/login`
}

export class ApiError extends Error {
  status: number
  detail: unknown
  constructor(status: number, message: string, detail: unknown = null) {
    super(message); this.name = "ApiError"; this.status = status; this.detail = detail
  }
}

export interface DataChangeEvent { id: number; source: string; occurred_at: string; epoch?: number; kind?: "change" | "rollback" }

const liveRefreshSubscribers = new Set<(e: DataChangeEvent) => void>()
const notificationSubscribers = new Set<(e: DataChangeEvent) => void>()
let sharedEventSource: EventSource | undefined, pollTimer: ReturnType<typeof setInterval> | undefined
let lastVersion = -1, lastPollEpoch = -1

const notifyAll = (e: DataChangeEvent, includeLive = true) => {
  notificationSubscribers.forEach(s => s(e))
  includeLive && liveRefreshSubscribers.forEach(s => s(e))
}

export function syncDataEpoch(epoch: number | null | undefined) {
  if (epoch === null || epoch === undefined || !Number.isFinite(epoch)) return
  const prev = currentDataEpoch
  currentDataEpoch = epoch
  if (prev !== null && epoch !== prev) {
    notifyAll({ id: Date.now(), source: "", occurred_at: new Date().toISOString(), epoch, kind: "rollback" })
  }
}

async function rawFetch(path: string, options: RequestInit = {}, jsonHeader = true) {
  const token = getToken(), m = String(options.method || "GET").toUpperCase()
  const res = await fetch(path, {
    ...options,
    headers: {
      ...(jsonHeader ? { "Content-Type": "application/json" } : {}),
      "X-ERP-Client-ID": clientId,
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(WRITE_METHODS.has(m) && currentDataEpoch !== null ? { "X-ERP-Data-Epoch": String(currentDataEpoch) } : {}),
      ...((options.headers as Record<string, string> | undefined) || {})
    }
  })
  const rawEp = res.headers.get("X-ERP-Data-Epoch")
  if (rawEp !== null && rawEp.trim() !== "") syncDataEpoch(Number(rawEp))
  if (res.status === 401) { removeToken(); redirectToLogin() }
  if (!res.ok) {
    let detail: unknown = null, message = `请求失败（${res.status}）`
    try { const d = await res.json(); detail = d.detail; message = backendErrorMessage(d, message) } catch {}
    const err = new ApiError(res.status, message, detail)
    if (err.status === 409 && err.detail && typeof err.detail === "object") {
      const det = err.detail as { code?: unknown; current_epoch?: unknown }
      if (det.code === "DATA_EPOCH_CHANGED") {
        const ep = Number(det.current_epoch)
        Number.isFinite(ep) ? syncDataEpoch(ep) : notifyAll({ id: Date.now(), source: "", occurred_at: new Date().toISOString(), kind: "rollback" })
        ElNotification({ title: "数据已被管理员全局回退", message: err.message, type: "error", position: "top-right", duration: 9000 })
      }
    }
    throw err
  }
  const refreshed = res.headers.get("X-Refreshed-Token")
  if (refreshed) setToken(refreshed)
  return res
}

export async function api<T = any>(path: string, options: RequestInit = {}): Promise<T> {
  const res = await rawFetch(path, options, true)
  return res.status === 204 ? (undefined as T) : res.json()
}
export async function apiBlob(path: string, options: RequestInit = {}): Promise<Blob> {
  return (await rawFetch(path, options, false)).blob()
}

const hasSubs = () => liveRefreshSubscribers.size > 0 || notificationSubscribers.size > 0
const realtimeMode = (import.meta.env.VITE_REALTIME_MODE as string | undefined) || "sse"

function startStream() {
  if (!hasSubs()) return
  if (realtimeMode === "poll") {
    if (pollTimer) return
    const tick = async () => {
      try {
        const d = await api<{ version: number; epoch?: number }>("/api/version")
        const nextEp = typeof d.epoch === "number" ? d.epoch : lastPollEpoch
        const epChanged = lastPollEpoch >= 0 && nextEp !== lastPollEpoch
        if ((lastVersion >= 0 && d.version !== lastVersion) || epChanged) {
          notifyAll({ id: d.version, source: "", occurred_at: new Date().toISOString(), epoch: nextEp, kind: epChanged ? "rollback" : "change" })
        }
        lastVersion = d.version; lastPollEpoch = nextEp
      } catch {}
    }
    void tick(); pollTimer = setInterval(tick, 15000); return
  }
  if (sharedEventSource) return
  sharedEventSource = new EventSource("/api/events")
  sharedEventSource.addEventListener("data-change", (m) => {
    const ev = JSON.parse((m as MessageEvent).data) as DataChangeEvent
    notifyAll(ev, ev.source !== clientId)
  })
}
function stopStreamIfIdle() {
  if (hasSubs()) return
  if (pollTimer) clearInterval(pollTimer); pollTimer = undefined; lastVersion = -1; lastPollEpoch = -1
  sharedEventSource?.close(); sharedEventSource = undefined
}

export function subscribeDataChanges(subscriber: (e: DataChangeEvent) => void) {
  notificationSubscribers.add(subscriber); startStream()
  return () => { notificationSubscribers.delete(subscriber); stopStreamIfIdle() }
}

export function useLiveRefresh(refresh: () => void | Promise<void>, accepts: (e: DataChangeEvent) => boolean = () => true) {
  let timer: ReturnType<typeof setTimeout> | undefined, busy = false, pending = false, active = false
  const run = () => {
    if (timer) clearTimeout(timer)
    timer = setTimeout(async () => {
      if (busy) { pending = true; return }
      busy = true
      try { await refresh() } finally { busy = false; if (pending) { pending = false; run() } }
    }, 250)
  }
  const sub = (e: DataChangeEvent) => { accepts(e) && run() }
  const on = () => { if (!active) { active = true; liveRefreshSubscribers.add(sub); startStream() } }
  const off = () => { if (active) { active = false; liveRefreshSubscribers.delete(sub); stopStreamIfIdle() } }
  onBeforeUnmount(() => { if (timer) clearTimeout(timer); off() })
  onMounted(on); onActivated(on); onDeactivated(off)
}

export const money = (v: number | string = 0) => new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" }).format(Number(v))
export function compactQty(v: number | string = 0, maximumFractionDigits = 3) {
  const a = Math.abs(Number(v) || 0)
  return a >= 10000 ? `${new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 3 }).format(a / 10000)}万` : new Intl.NumberFormat("zh-CN", { maximumFractionDigits }).format(a)
}
export const qty = (v: number | string = 0) => compactQty(v, 3)
export const productQty = (v: number | string = 0) => compactQty(v, 0)
export const stockQty = (v: number | string = 0, integer = false) => compactQty(Math.max(Number(v) || 0, 0), integer ? 0 : 3)
export const formatTime = (v?: string) => (v ? new Date(v).toLocaleString("zh-CN", { hour12: false }) : "-")
export function formatDate(v?: string) {
  if (!v) return "-"
  const d = new Date(v)
  return Number.isNaN(d.getTime()) ? "-" : [d.getFullYear(), String(d.getMonth() + 1).padStart(2, "0"), String(d.getDate()).padStart(2, "0")].join("-")
}

export const txLabels: Record<string, string> = {
  OPENING: "期初库存", PURCHASE_IN: "采购入库", GENERAL_IN: "普通入库", MANUAL_IN: "成品入库", ASSEMBLY_IN: "生产入库",
  SEMI_FINISHED_IN: "半成品入库", PROCESS_OUT: "外协加工出库", PROCESS_RETURN_IN: "外协回厂入库", SALE_RETURN_IN: "客户退货入库",
  PRODUCTION_OUT: "生产领料出库", PRODUCTION_RETURN: "生产退料入库", MANUAL_OUT: "手工出库", GENERAL_OUT: "普通出库",
  SALE_OUT: "客单出库", SAMPLE_ADJUST: "样品调整", REVERSAL: "冲销"
}
export const statusMap: Record<string, { label: string; type: string }> = {
  DRAFT: { label: "草稿", type: "info" }, CONFIRMED: { label: "检查库存", type: "primary" }, WAITING_MATERIALS: { label: "待生产 / 备货", type: "warning" },
  READY_TO_SHIP: { label: "待出库", type: "success" }, PARTIALLY_SHIPPED: { label: "部分出库", type: "warning" }, FULFILLED: { label: "已出库", type: "success" }, CANCELLED: { label: "已取消", type: "danger" }
}

async function v1Request<T = any>(endpoint: string, method: "GET" | "POST" = "GET", body?: unknown): Promise<{ code: number; data: T; message: string }> {
  const base = (import.meta.env.VITE_BASE_URL as string | undefined) || "/api/v1", token = getToken()
  const res = await fetch(`${base}/${endpoint}`, {
    method, headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    ...(body !== undefined ? { body: JSON.stringify(body) } : {})
  })
  const refreshed = res.headers.get("X-Refreshed-Token")
  if (refreshed) setToken(refreshed)
  let data: any = null
  try { data = await res.json() } catch {}
  if (!res.ok || data?.code === undefined || data.code !== 0) {
    const msg = backendErrorMessage(data, data?.message || (res.status === 401 ? "账号或密码错误" : `请求失败（${res.status}）`))
    ElMessage({ type: "error", message: msg, grouping: true })
    if (res.status === 401 || data?.code === 401) { removeToken(); redirectToLogin() }
    throw new ApiError(res.status, msg, data?.detail ?? data)
  }
  return data
}
export const loginApi = (d: { username: string; password: string }) => v1Request<{ token: string }>("auth/login", "POST", d)
export const getAuthStatusApi = () => v1Request<{ initialized: boolean; registration_open: boolean }>("auth/status", "GET")
export const registerApi = (d: { username: string; password: string; display_name?: string; website?: string }) => v1Request<{ token: string; username: string; display_name: string; role: string; is_first_admin: boolean }>("auth/register", "POST", d)
export const changePasswordApi = (d: { old_password: string; new_password: string }) => v1Request<{ ok: boolean; token?: string }>("auth/change-password", "POST", d)
export const getCurrentUserApi = () => v1Request<{ username: string; roles: string[]; permissions: string[]; must_change_password?: boolean; navigation_config?: { root_order: string[]; hidden_roots: string[]; child_order: Record<string, string[]> } }>("users/me", "GET")
