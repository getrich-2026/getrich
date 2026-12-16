-- 067_diag_snapshot_soft_delete.sql
-- P1-2 持仓诊断历史快照软删除：
--   1. diag.portfolio_snapshot 新增 deleted_at（可空 TIMESTAMPTZ）。
--   2. 为未删除快照列表分页建立部分索引 idx_snapshot_user_active。
--
-- 边界说明：
--   - 本期仅支持用户侧历史记录软删除，不物理清理 diag.portfolio_snapshot /
--     diag.diagnosis_run（跨用户计算缓存）与 app.product_events（T10 统计审计真源）。
--   - 软删除事务内联动撤销关联 diag.share_token，但不等同于隐私彻底清除。

ALTER TABLE diag.portfolio_snapshot
    ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;

COMMENT ON COLUMN diag.portfolio_snapshot.deleted_at IS
    '历史快照软删除时间戳；非空表示用户已删除该记录，列表与详情读取不可见且关联分享已失效，计算缓存与统计审计保留。';

CREATE INDEX IF NOT EXISTS idx_snapshot_user_active
    ON diag.portfolio_snapshot (user_id, created_at DESC, snapshot_id DESC)
    WHERE deleted_at IS NULL;
