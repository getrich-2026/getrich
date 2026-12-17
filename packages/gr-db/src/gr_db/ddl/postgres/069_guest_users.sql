-- 内测游客复用用户主键，保留全部存量账号及其内部账号标记。
ALTER TABLE app.users
    ADD COLUMN IF NOT EXISTS is_guest BOOLEAN NOT NULL DEFAULT FALSE;

COMMENT ON COLUMN app.users.is_guest IS
    '小范围无登录内测游客账号标记；仅在 GETRICH_ALLOW_GUEST_AUTH=true 时签发与放行，T10 统计报表默认排除。';

CREATE INDEX IF NOT EXISTS idx_users_is_guest
    ON app.users (id)
    WHERE is_guest = TRUE;
