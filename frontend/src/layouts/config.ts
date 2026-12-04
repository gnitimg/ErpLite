import { LayoutModeEnum } from "@@/constants/app-key"
import { getLayoutsConfig } from "@@/utils/local-storage"

export interface LayoutsConfig {
  showSettings: boolean; layoutMode: LayoutModeEnum; showTagsView: boolean; showLogo: boolean
  fixedHeader: boolean; showFooter: boolean; showNotify: boolean; showThemeSwitch: boolean
  showScreenfull: boolean; showSearchMenu: boolean; cacheTagsView: boolean; showWatermark: boolean
  showGreyMode: boolean; showColorWeakness: boolean
}

const DEFAULT_CONFIG: LayoutsConfig = {
  showSettings: false, layoutMode: LayoutModeEnum.Left, showTagsView: true, fixedHeader: true, showFooter: true,
  showLogo: true, showNotify: true, showThemeSwitch: false, showScreenfull: true, showSearchMenu: true,
  cacheTagsView: false, showWatermark: false, showGreyMode: false, showColorWeakness: false
}

export const layoutsConfig: LayoutsConfig = {
  ...DEFAULT_CONFIG, ...getLayoutsConfig(), showSettings: false, showWatermark: false, showThemeSwitch: false
}
