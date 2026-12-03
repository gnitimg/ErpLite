import { describe, expect, it } from "vitest"
import { constantRoutes } from "@/router"

function topLevelTitle(route: (typeof constantRoutes)[number]) {
  if (route.path === "/") return route.children?.[0]?.meta?.title
  return route.meta?.title
}

function routeByPath(path: string) {
  const route = constantRoutes.find(item => item.path === path)
  if (!route) throw new Error(`Missing route: ${path}`)
  return route
}

function visibleChildTitles(path: string) {
  return routeByPath(path).children
    ?.filter(child => !child.meta?.hidden)
    .map(child => child.meta?.title)
}

function hiddenChildPaths(path: string) {
  return routeByPath(path).children
    ?.filter(child => child.meta?.hidden)
    .map(child => child.path)
}

describe("Lite V1 navigation contract", () => {
  it("exposes the seven daily operating concepts", () => {
    const visibleTitles = constantRoutes
      .filter(route => !route.meta?.hidden)
      .map(topLevelTitle)

    expect(visibleTitles).toEqual([
      "总览",
      "销售",
      "采购",
      "生产",
      "出入库",
      "库存",
      "资料与设置"
    ])
  })

  it("groups daily tasks into no more than four second-level entries", () => {
    expect(visibleChildTitles("/lite-orders")).toEqual(["客户订单", "销售出库与退货", "应收与收款"])
    expect(visibleChildTitles("/lite-production")).toEqual(["排产看板", "完工登记", "外协加工"])
    expect(visibleChildTitles("/lite-inventory")).toEqual(["库存总览", "样品库存", "盘点与对账"])
    expect(visibleChildTitles("/lite-stock-documents")).toEqual(["库存单据", "库存流水"])
    expect(visibleChildTitles("/lite-purchase")).toEqual(["采购需求", "到货登记"])
    expect(visibleChildTitles("/lite-settings")).toEqual(["物料资料", "业务规则", "生产参数", "系统维护"])

    for (const path of ["/lite-orders", "/lite-production", "/lite-inventory", "/lite-stock-documents", "/lite-purchase", "/lite-settings"]) {
      expect(visibleChildTitles(path)?.length).toBeLessThanOrEqual(4)
    }
  })

  it("exposes receivables under sales and keeps legacy finance route hidden", () => {
    const orders = routeByPath("/lite-orders")
    const financeEntry = orders.children?.find(child => child.path === "finance")
    expect(financeEntry?.meta?.title).toBe("应收与收款")
    expect(financeEntry?.meta?.hidden).not.toBe(true)

    const legacyFinance = routeByPath("/lite-finance")
    expect(legacyFinance.meta?.hidden).toBe(true)
  })

  it("keeps replaced Lite entry points as hidden compatibility redirects", () => {
    expect(hiddenChildPaths("/lite-inventory")).toEqual([
      "operations",
      "history",
      "materials",
      "products",
      "reconciliation",
      "documents",
      "movements"
    ])
    expect(hiddenChildPaths("/lite-settings")).toEqual([
      "products",
      "materials",
      "calendar",
      "print",
      "backups",
      "users",
      "logs"
    ])
  })

  it("keeps Full routes compatible but hidden from Lite navigation", () => {
    const hiddenPaths = constantRoutes
      .filter(route => route.meta?.hidden)
      .map(route => route.path)

    expect(hiddenPaths).toEqual(expect.arrayContaining([
      "/master-data",
      "/warehouse",
      "/operations",
      "/logs",
      "/system"
    ]))
  })
})
