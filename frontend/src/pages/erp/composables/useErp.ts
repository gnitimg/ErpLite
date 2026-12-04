import { ElMessage, ElMessageBox } from "element-plus"
import { api } from "../api"

export const today = () => new Date().toISOString().slice(0, 10)
export const round2 = (v: number) => Math.round((Number(v) || 0) * 100) / 100

export async function upsertDraft(editingDraftId: number | null, entry_type: string, title: string, payload: Record<string, any>) {
  return editingDraftId
    ? api(`/api/drafts/${editingDraftId}`, { method: "PUT", body: JSON.stringify({ title, payload }) })
    : api("/api/drafts", { method: "POST", body: JSON.stringify({ entry_type, title, payload }) })
}

export async function submitDraftOrApi(
  editingDraftId: number | null,
  title: string,
  payload: Record<string, any>,
  directPath: string,
  directBody: Record<string, any> = payload
) {
  if (editingDraftId) {
    await api(`/api/drafts/${editingDraftId}`, { method: "PUT", body: JSON.stringify({ title, payload }) })
    return api(`/api/drafts/${editingDraftId}/submit`, { method: "POST" })
  }
  return api(directPath, { method: "POST", body: JSON.stringify(directBody) })
}

export async function runWithConfirm(msg: string, title: string, fn: () => Promise<void>, type: "warning" | "info" = "warning") {
  try {
    await ElMessageBox.confirm(msg, title, { type })
    await fn()
  } catch (e: any) {
    if (e !== "cancel" && e !== "close") ElMessage.error(e.message || String(e))
  }
}
