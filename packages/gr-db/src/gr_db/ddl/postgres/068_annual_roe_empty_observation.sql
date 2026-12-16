-- 068_annual_roe_empty_observation.sql
-- P1-3 新股年报 ROE 空观察冷却记录表：
--   1. 记录 diagnosis_daily 对尚无 12-31 年报记录的在市标的探测 Tushare fina_indicator
--      返回空结果的证据与下次重探日期（默认 14 天冷却窗口）。
--   2. 仅在阶段 A 只读过滤与阶段 B 发布事务内原子更新，不污染业务表 fundamental.indicator_q，
--      也不纳入 054 诊断业务输入保护触发器。
--   3. 当真实年报通过日增量或到期/手动重探入库时，阶段 B 同事务自动清理对应空观察记录。

CREATE TABLE IF NOT EXISTS ops.annual_roe_empty_observation (
    source          VARCHAR(32) NOT NULL CHECK (btrim(source) <> ''),
    instrument_id   BIGINT NOT NULL REFERENCES meta.instruments(instrument_id),
    period          DATE NOT NULL CHECK (
        extract(month FROM period) = 12 AND extract(day FROM period) = 31
    ),
    observed_day    DATE NOT NULL,
    observed_at     TIMESTAMPTZ NOT NULL,
    next_probe_day  DATE NOT NULL CHECK (next_probe_day >= observed_day),
    empty_count     INTEGER NOT NULL DEFAULT 1 CHECK (empty_count > 0),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source, instrument_id, period)
);

CREATE INDEX IF NOT EXISTS idx_annual_roe_empty_obs_next_probe
    ON ops.annual_roe_empty_observation (source, next_probe_day);

COMMENT ON TABLE ops.annual_roe_empty_observation IS
    '新股或尚无年报标的向供应商探测年度 ROE 返回空结果的冷却记录表，用于跳过冷却期内重复空查并保留审计证据。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.source IS
    '数据供应商标识（当前固定为 tushare）。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.instrument_id IS
    '证券内部主键，引用 meta.instruments(instrument_id)。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.period IS
    '被探测的年报报告期（固定为 YYYY-12-31，与 fundamental.indicator_q.end_date 口径一致）。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.observed_day IS
    '执行该次空观察探测对应的诊断目标交易日（Asia/Shanghai 事件日）。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.observed_at IS
    '实际向供应商发起查询并确认返回空的带时区时间戳。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.next_probe_day IS
    '冷却期截止日期；当目标交易日大于等于该日期时重新探测，亦可通过 --refresh-empty-roe 强制绕过。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.empty_count IS
    '该标的对应该报告期累计连续探测为空的次数。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.created_at IS
    '首次记录空观察的数据库写入时间。';
COMMENT ON COLUMN ops.annual_roe_empty_observation.updated_at IS
    '最近一次更新该空观察记录的数据库写入时间。';
