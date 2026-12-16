-- 066_telemetry_events.sql
-- T10 外测埋点与队列统计基建：
--   1. app.users.is_internal：团队、开发、测试账号隔离标记（统计默认排除）。
--   2. app.product_events：极简只追加（append-only）产品事件日志表。
--
-- 设计约束：
--   - 所有事件名与 source（server/client）通过白名单 CHECK 强制隔离，防止客户端伪造服务端事实。
--   - diagnosis.share_viewed 强制 user_id IS NULL，从数据层保证匿名分享浏览绝不计入分享者复访。
--   - occurred_at 始终由服务端 now() 写入，避免客户端时钟漂移污染 14/28 日队列窗口。
--   - properties 仅存受控低敏结构化字段，不存持仓明文、股票清单或个人敏感信息。

CREATE SCHEMA IF NOT EXISTS app;

-- ---------------------------------------------------------------------------
-- 1. 团队 / 开发 / 测试账号隔离标记
-- ---------------------------------------------------------------------------

ALTER TABLE app.users
    ADD COLUMN IF NOT EXISTS is_internal BOOLEAN NOT NULL DEFAULT FALSE;

COMMENT ON COLUMN app.users.is_internal IS
    '团队、开发与测试账号隔离标记；外测留存队列与转化漏斗默认排除 is_internal = TRUE 的账号。';

UPDATE app.users
SET is_internal = TRUE
WHERE email = 'demo@getrich.io'
  AND is_internal = FALSE;

CREATE INDEX IF NOT EXISTS idx_users_is_internal
    ON app.users (id)
    WHERE is_internal = TRUE;

-- ---------------------------------------------------------------------------
-- 2. 极简产品事件表（append-only）
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS app.product_events (
    id          BIGSERIAL       PRIMARY KEY,
    event_name  VARCHAR(64)     NOT NULL,
    source      VARCHAR(16)     NOT NULL,
    user_id     UUID            REFERENCES app.users(id),
    session_id  VARCHAR(64),
    snapshot_id UUID,
    request_id  VARCHAR(64),
    properties  JSONB           NOT NULL DEFAULT '{}'::jsonb,
    occurred_at TIMESTAMPTZ     NOT NULL DEFAULT now(),
    created_at  TIMESTAMPTZ     NOT NULL DEFAULT now(),
    CONSTRAINT chk_product_events_source
        CHECK (source IN ('server', 'client')),
    CONSTRAINT chk_product_events_source_event
        CHECK (
            (
                source = 'server'
                AND event_name IN (
                    'auth.register',
                    'auth.login',
                    'diagnosis.snapshot_created',
                    'diagnosis.snapshot_failed',
                    'diagnosis.snapshot_recomputed',
                    'diagnosis.report_viewed',
                    'diagnosis.share_created',
                    'diagnosis.share_revoked',
                    'diagnosis.share_viewed'
                )
            )
            OR (
                source = 'client'
                AND event_name IN (
                    'diagnosis.entry_viewed',
                    'diagnosis.input_started',
                    'diagnosis.submit_abandoned',
                    'diagnosis.result_exported'
                )
            )
        ),
    CONSTRAINT chk_product_events_user_scope
        CHECK (
            (event_name = 'diagnosis.share_viewed' AND user_id IS NULL)
            OR (event_name <> 'diagnosis.share_viewed' AND user_id IS NOT NULL)
        ),
    CONSTRAINT chk_product_events_properties_object
        CHECK (jsonb_typeof(properties) = 'object')
);

COMMENT ON TABLE app.product_events IS
    '外测产品埋点事件日志（append-only），同时支撑转化漏斗、操作频次与 14/28 日复访队列统计。归属包 gr-api。';
COMMENT ON COLUMN app.product_events.event_name IS
    '白名单事件名：服务端事实事件（auth.*/diagnosis.*）与前端交互事件（entry_viewed/input_started/submit_abandoned/result_exported）。';
COMMENT ON COLUMN app.product_events.source IS
    '事件来源：server 为后端接口真实事实，client 为前端经白名单上报的交互事件。';
COMMENT ON COLUMN app.product_events.user_id IS
    '触发事件的用户 UUID（关联 app.users.id）；diagnosis.share_viewed 强制为空，避免匿名分享访问归因给分享者。';
COMMENT ON COLUMN app.product_events.session_id IS
    '前端生成的会话标识，用于串联单次诊断录入到提交或放弃的漏斗步骤；服务端事件可为空。';
COMMENT ON COLUMN app.product_events.snapshot_id IS
    '关联的诊断快照 UUID（软引用 diag.portfolio_snapshot.snapshot_id，不建外键以免影响后续软删或未提交态上报）。';
COMMENT ON COLUMN app.product_events.request_id IS
    '关联 HTTP 请求的 X-Request-Id，便于问题排查与去重核对。';
COMMENT ON COLUMN app.product_events.properties IS
    '受控低敏 JSON 对象属性（如 intent、holding_count、error_code、abandon_reason 等），严禁写入持仓明细或 PII。';
COMMENT ON COLUMN app.product_events.occurred_at IS
    '服务端记录的事件发生时间（TIMESTAMPTZ，Asia/Shanghai 队列切分基准），统一使用服务端时间防止客户端时钟漂移。';

CREATE INDEX IF NOT EXISTS idx_product_events_occurred
    ON app.product_events (occurred_at DESC);

CREATE INDEX IF NOT EXISTS idx_product_events_user_occurred
    ON app.product_events (user_id, occurred_at DESC)
    WHERE user_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_product_events_name_occurred
    ON app.product_events (event_name, occurred_at DESC);
