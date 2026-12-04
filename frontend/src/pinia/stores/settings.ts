import type { Ref } from "vue"
import type { LayoutsConfig } from "@/layouts/config"
import { setLayoutsConfig } from "@@/utils/local-storage"
import { layoutsConfig } from "@/layouts/config"
import { pinia } from "@/pinia"

type SettingsStore = { [K in keyof LayoutsConfig]: Ref<LayoutsConfig[K]> }
type Key = keyof SettingsStore

export const useSettingsStore = defineStore("settings", () => {
  const state = {} as SettingsStore
  const sync = () => setLayoutsConfig(Object.fromEntries(Object.entries(state).map(([k, r]) => [k, (r as Ref<any>).value])) as LayoutsConfig)
  for (const [key, value] of Object.entries(layoutsConfig)) {
    const refVal = ref(value)
    // @ts-expect-error ignore
    state[key as Key] = refVal
    watch(refVal, sync)
  }
  return state
})

export function useSettingsStoreOutside() { return useSettingsStore(pinia) }
