import type { RouteRecordRaw } from "vue-router"
import { createRouter } from "vue-router"
import { DASHBOARD_PATH, REDIRECT_PATH, routerConfig } from "@/router/config"
import { registerNavigationGuard } from "@/router/guard"

const Layouts = () => import("@/layouts/index.vue")
const p = (file: string) => () => import(`@/pages/erp/${file}.vue`)
const hiddenRedirect = (path: string, target: NonNullable<RouteRecordRaw["redirect"]>): RouteRecordRaw => ({ path, redirect: target, meta: { hidden: true } })

const pages = {
  dashboard: () => import("@/pages/erp/dashboard.vue"),
  inventory: () => import("@/pages/erp/inventory.vue"),
  samples: () => import("@/pages/erp/samples.vue"),
  reconcile: () => import("@/pages/erp/stock-reconciliation.vue"),
  orders: () => import("@/pages/erp/orders.vue"),
  purchase: () => import("@/pages/erp/purchase.vue"),
  scheduling: () => import("@/pages/erp/scheduling.vue"),
  production: () => import("@/pages/erp/production.vue"),
  external: () => import("@/pages/erp/external-processing.vue"),
  stockDoc: () => import("@/pages/erp/stock-document.vue"),
  arrival: () => import("@/pages/erp/purchase-arrival.vue"),
  finance: () => import("@/pages/erp/finance.vue"),
  documents: () => import("@/pages/erp/documents.vue"),
  movements: () => import("@/pages/erp/movements.vue"),
  opLogs: () => import("@/pages/erp/operation-logs.vue"),
  prodSettings: () => import("@/pages/erp/production-settings.vue"),
  printSettings: () => import("@/pages/erp/print-settings.vue"),
  backups: () => import("@/pages/erp/backups.vue"),
  users: () => import("@/pages/erp/users.vue"),
  calendar: () => import("@/pages/erp/production-calendar.vue"),
  products: () => import("@/pages/erp/products.vue"),
  workflow: () => import("@/pages/erp/workflow-settings.vue"),
  prodParams: () => import("@/pages/erp/production-parameters.vue"),
  sysMgmt: () => import("@/pages/erp/system-management.vue"),
}

const r = (path: string, name: string, component: any, meta: Record<string, any>): RouteRecordRaw => ({ path, component, name, meta })

export const constantRoutes: RouteRecordRaw[] = [
  { path: REDIRECT_PATH, component: Layouts, meta: { hidden: true }, children: [{ path: ":path(.*)", component: () => import("@/pages/redirect/index.vue") }] },
  { path: "/403", component: () => import("@/pages/error/403.vue"), meta: { hidden: true } },
  { path: "/404", component: () => import("@/pages/error/404.vue"), meta: { hidden: true }, alias: "/:pathMatch(.*)*" },
  { path: "/login", component: () => import("@/pages/login/index.vue"), meta: { hidden: true } },
  { path: "/register", component: () => import("@/pages/register/index.vue"), meta: { hidden: true } },
  { path: "/appearance", component: Layouts, meta: { hidden: true }, children: [r("theme", "ThemeSettings", () => import("@/pages/settings/theme.vue"), { title: "主题设置", hidden: true })] },
  { path: "/", component: Layouts, redirect: DASHBOARD_PATH, children: [r("dashboard", "Dashboard", pages.dashboard, { title: "总览", elIcon: "Odometer", affix: true })] },
  {
    path: "/master-data", component: Layouts, name: "MasterData",
    redirect: { path: "/lite-settings/items", query: { scope: "PART" } },
    meta: { title: "物料目录", elIcon: "Collection", alwaysShow: true, hidden: true },
    children: [
      hiddenRedirect("parts", to => ({ path: "/lite-settings/items", query: { ...to.query, scope: "PART" } })),
      hiddenRedirect("products", to => ({ path: "/lite-settings/items", query: { ...to.query, scope: "PRODUCT" } })),
      hiddenRedirect("production-resources", { path: "/lite-settings/items", query: { scope: "PRODUCT" } }),
      hiddenRedirect("samples", "/warehouse/samples")
    ]
  },
  {
    path: "/warehouse", component: Layouts, redirect: "/warehouse/parts-inventory", name: "Warehouse",
    meta: { title: "库存管理", elIcon: "House", alwaysShow: true, hidden: true },
    children: [
      r("parts-inventory", "PartsInventory", pages.inventory, { title: "零件库存", elIcon: "Cpu", inventoryKind: "PART", keepAlive: true }),
      r("products-inventory", "ProductsInventory", pages.inventory, { title: "产品库存", elIcon: "Box", inventoryKind: "PRODUCT", keepAlive: true }),
      r("samples", "Samples", pages.samples, { title: "样品库存", elIcon: "Present", keepAlive: true }),
      r("reconciliation", "StockReconciliation", pages.reconcile, { title: "库存盘点与对账", elIcon: "Histogram", keepAlive: true }),
      hiddenRedirect("inventory", "/warehouse/parts-inventory"),
      hiddenRedirect("production", "/operations/production"),
      hiddenRedirect("operations", "/operations/stock-operations"),
      hiddenRedirect("movements", "/logs/stock")
    ]
  },
  {
    path: "/operations", component: Layouts, redirect: "/operations/orders", name: "BusinessOperations",
    meta: { title: "业务处理", elIcon: "Tickets", alwaysShow: true, hidden: true },
    children: [
      r("orders", "Orders", pages.orders, { title: "客户订单", elIcon: "Tickets", keepAlive: true }),
      r("purchase", "PurchaseRequirements", pages.purchase, { title: "待购买", elIcon: "ShoppingCart", keepAlive: true }),
      r("scheduling", "Scheduling", pages.scheduling, { title: "订单排产", elIcon: "Calendar", keepAlive: true }),
      r("production", "Production", pages.production, { title: "生产入库", elIcon: "Tools", keepAlive: true }),
      r("external-processing", "ExternalProcessing", pages.external, { title: "外协加工", elIcon: "Van", keepAlive: true }),
      r("stock-operations", "StockOperations", pages.stockDoc, { title: "出入库作业", elIcon: "Sort", keepAlive: true }),
      r("purchase-arrival", "PurchaseArrival", pages.arrival, { title: "采购到货", elIcon: "Goods", keepAlive: true }),
      r("finance", "Finance", pages.finance, { title: "财务管理", elIcon: "Money", keepAlive: true })
    ]
  },
  {
    path: "/logs", component: Layouts, redirect: "/logs/stock", name: "LogManagement",
    meta: { title: "单据 / 日志", elIcon: "Document", alwaysShow: true, hidden: true },
    children: [
      r("inbound-documents", "InboundDocuments", pages.documents, { title: "入库单", elIcon: "DocumentAdd", documentDirection: "inbound", keepAlive: true }),
      r("outbound-documents", "OutboundDocuments", pages.documents, { title: "出库单", elIcon: "DocumentRemove", documentDirection: "outbound", keepAlive: true }),
      r("stock", "StockMovements", pages.movements, { title: "库存流水", elIcon: "List", stockView: "history", keepAlive: true }),
      r("system", "OperationLogs", pages.opLogs, { title: "系统操作日志", elIcon: "Tickets", keepAlive: true })
    ]
  },
  {
    path: "/system", component: Layouts, redirect: "/system/backups", name: "SystemManagement",
    meta: { title: "系统管理", elIcon: "Setting", alwaysShow: true, hidden: true },
    children: [
      r("production", "ProductionSettings", pages.prodSettings, { title: "生产设置", elIcon: "SetUp", keepAlive: true }),
      r("print", "PrintSettings", pages.printSettings, { title: "打印设置", elIcon: "Printer", keepAlive: true }),
      r("backups", "Backups", pages.backups, { title: "数据备份", elIcon: "RefreshLeft", roles: ["ADMIN"] }),
      r("users", "Users", pages.users, { title: "用户管理", elIcon: "User", keepAlive: true, roles: ["ADMIN"] }),
      r("calendar", "ProductionCalendar", pages.calendar, { title: "生产日历", elIcon: "Calendar", keepAlive: true })
    ]
  },
  {
    path: "/lite-orders", component: Layouts, redirect: "/lite-orders/list", name: "LiteOrdersRoot",
    meta: { title: "销售", elIcon: "Tickets", alwaysShow: true },
    children: [
      r("list", "LiteOrders", pages.orders, { title: "客户订单", keepAlive: true }),
      r("documents", "LiteSalesDocuments", pages.documents, { title: "销售出库与退货", documentContext: "sales", documentDirection: "outbound", keepAlive: true }),
      r("finance", "LiteFinance", pages.finance, { title: "应收与收款", keepAlive: true })
    ]
  },
  {
    path: "/lite-purchase", component: Layouts, redirect: "/lite-purchase/requirements", name: "LitePurchaseRoot",
    meta: { title: "采购", elIcon: "ShoppingCart", alwaysShow: true },
    children: [
      r("requirements", "LitePurchaseRequirements", pages.purchase, { title: "采购需求", keepAlive: true }),
      r("arrivals", "LitePurchaseArrival", pages.arrival, { title: "到货登记", keepAlive: true })
    ]
  },
  {
    path: "/lite-production", component: Layouts, redirect: "/lite-production/schedule", name: "LiteProductionRoot",
    meta: { title: "生产", elIcon: "Calendar", alwaysShow: true },
    children: [
      r("schedule", "LiteScheduling", pages.scheduling, { title: "排产看板", keepAlive: true }),
      r("completion", "LiteProductionCompletion", pages.production, { title: "完工登记", keepAlive: true }),
      r("external-processing", "LiteExternalProcessing", pages.external, { title: "外协加工", keepAlive: true })
    ]
  },
  {
    path: "/lite-stock-documents", component: Layouts, redirect: "/lite-stock-documents/list", name: "LiteStockDocumentsRoot",
    meta: { title: "出入库", elIcon: "Sort", alwaysShow: true },
    children: [
      r("list", "LiteStockDocuments", pages.documents, { title: "库存单据", documentContext: "inventory", documentDirection: "both", keepAlive: true }),
      r("history", "LiteInventoryHistory", pages.movements, { title: "库存流水", stockView: "history", keepAlive: true })
    ]
  },
  {
    path: "/lite-inventory", component: Layouts, redirect: "/lite-inventory/overview", name: "LiteInventoryRoot",
    meta: { title: "库存", elIcon: "House", alwaysShow: true },
    children: [
      r("overview", "LiteInventoryOverview", pages.inventory, { title: "库存总览", inventoryKind: "ALL", keepAlive: true }),
      hiddenRedirect("operations", to => ({ path: "/lite-stock-documents/list", query: to.query })),
      r("samples", "LiteSamples", pages.samples, { title: "样品库存", keepAlive: true }),
      r("stocktake", "LiteStocktake", pages.reconcile, { title: "盘点与对账", keepAlive: true }),
      hiddenRedirect("history", "/lite-stock-documents/history"),
      hiddenRedirect("materials", { path: "/lite-inventory/overview", query: { tab: "materials" } }),
      hiddenRedirect("products", { path: "/lite-inventory/overview", query: { tab: "products" } }),
      hiddenRedirect("reconciliation", "/lite-inventory/stocktake"),
      hiddenRedirect("documents", { path: "/lite-stock-documents/list", query: { direction: "inbound" } }),
      hiddenRedirect("movements", "/lite-stock-documents/history")
    ]
  },
  {
    path: "/lite-finance", component: Layouts, name: "LiteFinanceLegacyRoot", meta: { hidden: true },
    redirect: to => ({ path: "/lite-orders/finance", query: to.query }),
    children: [hiddenRedirect("receivables", to => ({ path: "/lite-orders/finance", query: to.query }))]
  },
  {
    path: "/lite-catalog", component: Layouts, name: "LiteCatalogLegacyRoot", meta: { hidden: true },
    redirect: to => ({ path: "/lite-settings/items", query: to.query }),
    children: [
      hiddenRedirect("items", to => ({ path: "/lite-settings/items", query: to.query })),
      hiddenRedirect("products", to => ({ path: "/lite-settings/items", query: { ...to.query, scope: "PRODUCT" } })),
      hiddenRedirect("materials", to => ({ path: "/lite-settings/items", query: { ...to.query, scope: "PART" } }))
    ]
  },
  {
    path: "/lite-settings", component: Layouts, redirect: "/lite-settings/items", name: "LiteSettingsRoot",
    meta: { title: "资料与设置", elIcon: "Setting", alwaysShow: true },
    children: [
      r("items", "LiteCatalogItems", pages.products, { title: "物料资料", keepAlive: true }),
      r("workflow", "LiteWorkflowSettings", pages.workflow, { title: "业务规则", keepAlive: true }),
      r("production", "LiteProductionParameters", pages.prodParams, { title: "生产参数", keepAlive: true }),
      r("system", "LiteSystemManagement", pages.sysMgmt, { title: "系统维护", keepAlive: true }),
      hiddenRedirect("products", { path: "/lite-settings/items", query: { scope: "PRODUCT" } }),
      hiddenRedirect("materials", { path: "/lite-settings/items", query: { scope: "PART" } }),
      hiddenRedirect("calendar", { path: "/lite-settings/production", query: { tab: "calendar" } }),
      hiddenRedirect("print", { path: "/lite-settings/system", query: { tab: "print" } }),
      hiddenRedirect("backups", { path: "/lite-settings/system", query: { tab: "backups" } }),
      hiddenRedirect("users", { path: "/lite-settings/system", query: { tab: "users" } }),
      hiddenRedirect("logs", { path: "/lite-settings/system", query: { tab: "logs" } })
    ]
  }
]

void p

export const dynamicRoutes: RouteRecordRaw[] = []

export const router = createRouter({ history: routerConfig.history, routes: constantRoutes })

function collectRouteNames(list: RouteRecordRaw[], out = new Set<RouteRecordRaw["name"]>()): Set<RouteRecordRaw["name"]> {
  for (const route of list) {
    if (route.name) out.add(route.name)
    if (route.children?.length) collectRouteNames(route.children, out)
  }
  return out
}

export function resetRouter() {
  try {
    const dynamicNames = collectRouteNames(dynamicRoutes)
    router.getRoutes().forEach(({ name }) => {
      if (name && dynamicNames.has(name) && router.hasRoute(name)) router.removeRoute(name)
    })
  } catch {
    location.reload()
  }
}

registerNavigationGuard(router)
