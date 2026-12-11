-- 扩大 market.option_greeks_1d 的 theta / vega / rho 整数容量至 NUMERIC(20,8)。
-- 2026-11-08 与 2026-12-11 实测：高价商品与股指期权（GFEX/SHFE/CZCE/CFFEX）按标的报价单位计算的
-- Theta（按年）、Vega、Rho 绝对值可超过原 NUMERIC(12,8) 的 9999.99999999 上限（可达数十万至百万级）。
-- 同小数位扩精度在 PostgreSQL 为纯元数据 O(1) 变更，无需重写表，保留全部八位小数与固定模型口径。
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE market.option_greeks_1d
    ALTER COLUMN theta TYPE NUMERIC(20,8),
    ALTER COLUMN vega TYPE NUMERIC(20,8),
    ALTER COLUMN rho TYPE NUMERIC(20,8);
