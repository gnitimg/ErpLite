import type { RouteLocationNormalizedGeneric } from "vue-router"
import { getCachedViews, getVisitedViews, setCachedViews, setVisitedViews } from "@@/utils/local-storage"
import { pinia } from "@/pinia"
import { useSettingsStore } from "./settings"

export type TagView = Partial<RouteLocationNormalizedGeneric>

export const useTagsViewStore = defineStore("tags-view", () => {
  const { cacheTagsView } = useSettingsStore()
  const visitedViews = ref<TagView[]>(cacheTagsView ? getVisitedViews() : [])
  const cachedViews = ref<string[]>(cacheTagsView ? getCachedViews() : [])
  watchEffect(() => { setVisitedViews(visitedViews.value); setCachedViews(cachedViews.value) })

  const addVisitedView = (v: TagView) => {
    const i = visitedViews.value.findIndex(x => x.path === v.path)
    if (i !== -1) visitedViews.value[i].fullPath !== v.fullPath && (visitedViews.value[i] = { ...v })
    else visitedViews.value.push({ ...v })
  }
  const addCachedView = (v: TagView) => {
    if (typeof v.name === "string" && !cachedViews.value.includes(v.name) && v.meta?.keepAlive) cachedViews.value.push(v.name)
  }
  const delVisitedView = (v: TagView) => { const i = visitedViews.value.findIndex(x => x.path === v.path); i !== -1 && visitedViews.value.splice(i, 1) }
  const delCachedView = (v: TagView) => { const i = typeof v.name === "string" ? cachedViews.value.indexOf(v.name) : -1; i !== -1 && cachedViews.value.splice(i, 1) }
  const delOthersVisitedViews = (v: TagView) => { visitedViews.value = visitedViews.value.filter(x => x.meta?.affix || x.path === v.path) }
  const delOthersCachedViews = (v: TagView) => { cachedViews.value = typeof v.name === "string" && cachedViews.value.includes(v.name) ? [v.name] : [] }
  const delAllVisitedViews = () => { visitedViews.value = visitedViews.value.filter(t => t.meta?.affix) }
  const delAllCachedViews = () => { cachedViews.value = [] }

  return { visitedViews, cachedViews, addVisitedView, addCachedView, delVisitedView, delCachedView, delOthersVisitedViews, delOthersCachedViews, delAllVisitedViews, delAllCachedViews }
})

export function useTagsViewStoreOutside() { return useTagsViewStore(pinia) }
