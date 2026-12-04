# 轻量 ERP（ErpLite）

面向中小制造企业的轻量级 ERP 系统：FastAPI + SQLAlchemy（MySQL / SQLite）+ Vue 3 + Element Plus。

## 核心模块

- **总览**：库存指标、低库存预警、待采购/待生产/待出库待办与近期流水
- **销售与财务**：客单生命周期、库存预留、分批出库与退换货（含残余价值池快照）、应收/收款核销与客户贷项退款
- **采购与外协**：BOM 展开采购汇总、到货预计与采购入库、外协送出与损耗成本吸收回厂
- **生产与排产**：O(1) 工作日历、自动/人工甘特排产、物料齐套预留与开工/完工/终止核算
- **系统与安全**：RBAC 权限、两层草稿与 5 分钟本人撤回、数据纪元全局回退防护、全量 ZIP/DB 备份恢复

## 快速启动

```bash
python run.py
```

## 验证命令

```bash
python -m pytest -q
pnpm --dir frontend test -- --run
pnpm --dir frontend run build:checked
```
