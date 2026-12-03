ALTER TABLE diag.portfolio_snapshot
    ADD COLUMN IF NOT EXISTS status VARCHAR(24),
    ADD COLUMN IF NOT EXISTS result_payload JSONB;

COMMENT ON COLUMN diag.portfolio_snapshot.status IS
    '快照业务状态。新快照在提交事务内写入终态，旧快照保留空值。';
COMMENT ON COLUMN diag.portfolio_snapshot.result_payload IS
    '提交时固化的完整诊断结果。空值表示旧快照需读取计算载体组装结果。';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
        WHERE conrelid = 'diag.portfolio_snapshot'::regclass
          AND conname = 'chk_portfolio_snapshot_status'
    ) THEN
        ALTER TABLE diag.portfolio_snapshot ADD CONSTRAINT chk_portfolio_snapshot_status
            CHECK (status IS NULL OR status IN
                ('pending', 'running', 'succeeded', 'partially_succeeded', 'failed'));
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'diag' AND table_name = 'diagnosis_run'
          AND column_name = 'status' AND character_maximum_length < 24
    ) THEN
        ALTER TABLE diag.diagnosis_run ALTER COLUMN status TYPE VARCHAR(24);
    END IF;
END
$$;

DO $$
DECLARE
    v1 CONSTANT text := 'v1-model-20261031';
    v2 CONSTANT text := 'v2-full-20261201';
    cutover CONSTANT date := DATE '2026-12-01';
    active_version text;
    source_params jsonb;
    expected_params jsonb;
    existing diag.spec_version%ROWTYPE;
    v2_exists boolean;
BEGIN
    LOCK TABLE diag.spec_version IN SHARE ROW EXCLUSIVE MODE;
    SELECT spec_version INTO active_version FROM diag.spec_version WHERE is_active;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'diagnosis has no active spec version';
    END IF;

    SELECT params INTO source_params FROM diag.spec_version WHERE spec_version = v1;
    expected_params := source_params || jsonb_build_object(
        'enabled_features', COALESCE(source_params->'enabled_features', '[]'::jsonb)
                            || '["qualitative_diagnosis"]'::jsonb,
        'blindspot_thresholds', '{
            "concentration": {
                "top1_high": 0.40, "top1_medium": 0.25, "top1_low": 0.18,
                "top3_high": 0.80, "top3_medium": 0.65,
                "top3_min_count_high": 4, "top3_min_count_medium": 5
            },
            "industry_concentration": {"high": 0.50, "medium": 0.35, "low": 0.25},
            "pseudo_diversification": {
                "avg_corr_high": 0.65, "avg_corr_medium": 0.50, "avg_corr_low": 0.40,
                "l3_l2_ratio_high": 0.45, "l3_l2_ratio_medium": 0.60,
                "l2_min_for_ratio": 4.0, "high_pair_min_count": 1
            },
            "style_bet": {
                "abs_z_high": 1.50, "abs_z_medium": 1.00, "abs_z_low": 0.75,
                "factor_share_high": 0.45, "factor_share_medium": 0.30,
                "factor_share_low": 0.20
            }
        }'::jsonb,
        'profile_thresholds', '{"min_resolved_weight_for_medium": 0.80, "max_findings": 3}'::jsonb
    );

    SELECT * INTO existing FROM diag.spec_version WHERE spec_version = v2;
    v2_exists := FOUND;
    IF v2_exists AND (
        source_params IS NULL OR existing.factor_model IS NOT NULL
        OR existing.factor_model_version IS NOT NULL
        OR existing.effective_from IS DISTINCT FROM cutover
        OR existing.params IS DISTINCT FROM expected_params
    ) THEN
        RAISE EXCEPTION 'immutable diagnosis spec definition mismatch: %', v2;
    END IF;

    IF active_version = v1 THEN
        IF v2_exists THEN
            RAISE EXCEPTION 'cannot activate retired diagnosis spec: %', v2;
        END IF;
        UPDATE diag.spec_version SET is_active = false, effective_to = cutover
        WHERE spec_version = v1;
        INSERT INTO diag.spec_version (spec_version, params, effective_from, is_active)
        VALUES (v2, expected_params, cutover, true);
    END IF;
END
$$;
