import { setCssVar } from "@@/utils/css"
import { getActiveThemeName, setActiveThemeName } from "@@/utils/local-storage"

export type ThemeName = "normal" | "dark" | "dark-blue"
const themeList: Array<{ title: string; name: ThemeName }> = [{ title: "默认", name: "normal" }, { title: "黑暗", name: "dark" }, { title: "深蓝", name: "dark-blue" }]
const activeThemeName = ref<ThemeName>(getActiveThemeName() || "normal")

function setTheme({ clientX, clientY }: MouseEvent, value: ThemeName) {
  setCssVar("--v3-theme-x", `${clientX}px`); setCssVar("--v3-theme-y", `${clientY}px`)
  setCssVar("--v3-theme-r", `${Math.hypot(Math.max(clientX, window.innerWidth - clientX), Math.max(clientY, window.innerHeight - clientY))}px`)
  const apply = () => { activeThemeName.value = value }
  document.startViewTransition ? document.startViewTransition(apply) : apply()
}
function initTheme() {
  watchEffect(() => {
    const v = activeThemeName.value
    document.documentElement.classList.remove(...themeList.map(i => i.name).filter(n => n !== v))
    document.documentElement.classList.add(v)
    setActiveThemeName(v)
  })
}
export function useTheme() { return { themeList, activeThemeName, initTheme, setTheme } }
