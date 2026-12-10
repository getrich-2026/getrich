ALTER TABLE market.stock_delisting ADD COLUMN IF NOT EXISTS source_symbol TEXT;
COMMENT ON COLUMN market.stock_delisting.source_symbol IS '入库时与标的绑定的原件代码。';

ALTER TABLE finance.dividend
    DROP CONSTRAINT IF EXISTS dividend_source_check,
    ADD CONSTRAINT dividend_source_check CHECK (source IN ('tushare', 'ricequant'));
ALTER TABLE finance.dividend_coverage
    DROP CONSTRAINT IF EXISTS dividend_coverage_source_check,
    ADD CONSTRAINT dividend_coverage_source_check CHECK (source IN ('tushare', 'ricequant'));

CREATE TABLE IF NOT EXISTS diag.replay_universe_manifest (
    data_version_id VARCHAR(64) PRIMARY KEY REFERENCES diag.data_publication(data_version_id),
    previous_data_version_id VARCHAR(64) REFERENCES diag.data_publication(data_version_id),
    policy_version TEXT NOT NULL CHECK (policy_version = 'rq-full-daily-v1'),
    dividend_source TEXT NOT NULL CHECK (dividend_source = 'ricequant'),
    coverage_start DATE NOT NULL CHECK (coverage_start >= DATE '2018-01-01'),
    through_date DATE NOT NULL CHECK (through_date >= coverage_start),
    batch_observed_at TIMESTAMPTZ NOT NULL,
    universe_hash VARCHAR(64) NOT NULL CHECK (universe_hash ~ '^[0-9a-f]{64}$'),
    members_hash VARCHAR(64) NOT NULL CHECK (members_hash ~ '^[0-9a-f]{64}$'),
    dividend_batch_sha256 VARCHAR(64) NOT NULL CHECK (dividend_batch_sha256 ~ '^[0-9a-f]{64}$'),
    delisting_raw_sha256 VARCHAR(64) NOT NULL CHECK (delisting_raw_sha256 ~ '^[0-9a-f]{64}$'),
    delisting_receipt_sha256 VARCHAR(64) NOT NULL CHECK (delisting_receipt_sha256 ~ '^[0-9a-f]{64}$'),
    covered_count INTEGER NOT NULL CHECK (covered_count > 0),
    created_xid BIGINT NOT NULL,
    CHECK (through_date < (batch_observed_at AT TIME ZONE 'Asia/Shanghai')::date)
);
CREATE INDEX IF NOT EXISTS idx_replay_manifest_delisting_sha
    ON diag.replay_universe_manifest (delisting_raw_sha256);

CREATE TABLE IF NOT EXISTS diag.replay_universe_member (
    data_version_id VARCHAR(64) NOT NULL REFERENCES diag.replay_universe_manifest(data_version_id),
    instrument_id BIGINT NOT NULL REFERENCES meta.instruments(instrument_id),
    dividend_raw_sha256 VARCHAR(64) NOT NULL CHECK (dividend_raw_sha256 ~ '^[0-9a-f]{64}$'),
    event_count INTEGER NOT NULL CHECK (event_count >= 0),
    event_digest VARCHAR(64) NOT NULL CHECK (event_digest ~ '^[0-9a-f]{64}$'),
    delist_date DATE,
    created_xid BIGINT NOT NULL,
    PRIMARY KEY (data_version_id, instrument_id),
    FOREIGN KEY (instrument_id, dividend_raw_sha256)
        REFERENCES finance.dividend_coverage(instrument_id, raw_sha256)
);
CREATE INDEX IF NOT EXISTS idx_replay_member_dividend_sha
    ON diag.replay_universe_member (instrument_id, dividend_raw_sha256);

CREATE TABLE IF NOT EXISTS diag.benchmark_version_binding (
    data_version_id VARCHAR(64) NOT NULL REFERENCES diag.data_publication(data_version_id),
    instrument_id BIGINT NOT NULL REFERENCES meta.instruments(instrument_id),
    symbol TEXT NOT NULL,
    version VARCHAR(64) NOT NULL CHECK (version ~ '^[0-9a-f]{64}$'),
    created_xid BIGINT NOT NULL,
    PRIMARY KEY (data_version_id, instrument_id)
);
CREATE INDEX IF NOT EXISTS idx_benchmark_binding_inst_ver
    ON diag.benchmark_version_binding (instrument_id, version);

CREATE INDEX IF NOT EXISTS idx_stock_delisting_raw_sha
    ON market.stock_delisting (raw_sha256, instrument_id, delist_date);

CREATE OR REPLACE FUNCTION diag.lock_replay_write()
RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
    -- 先校验隔离级别再取锁，避免错误隔离级别阻塞等待后才报错；锁后业务查询须刷新快照。
    IF current_setting('transaction_isolation') NOT IN ('read committed', 'read uncommitted') THEN
        RAISE EXCEPTION 'Replay writes require READ COMMITTED' USING ERRCODE='40001';
    END IF;
    PERFORM pg_advisory_xact_lock(7342061105);
END $$;

CREATE OR REPLACE FUNCTION diag.stamp_replay_seal()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    parent diag.data_publication%ROWTYPE;
BEGIN
    PERFORM diag.lock_replay_write();
    IF TG_TABLE_NAME = 'replay_universe_member' THEN
        IF NOT EXISTS (
            SELECT 1 FROM diag.replay_universe_manifest m
            JOIN finance.dividend_coverage c ON c.source=m.dividend_source
            WHERE m.data_version_id=NEW.data_version_id AND m.created_xid=txid_current()
              AND (c.instrument_id,c.raw_sha256)=(NEW.instrument_id,NEW.dividend_raw_sha256)
        ) THEN
            RAISE check_violation USING MESSAGE='Replay member requires a same-transaction manifest and matching source';
        END IF;
    ELSE
        SELECT * INTO parent FROM diag.data_publication WHERE data_version_id=NEW.data_version_id;
        IF parent.created_xid IS DISTINCT FROM txid_current() THEN
            RAISE check_violation USING MESSAGE='Replay seal requires a same-transaction publication';
        END IF;
        IF TG_TABLE_NAME = 'replay_universe_manifest' THEN
            IF NEW.through_date<>parent.as_of_date OR NEW.batch_observed_at>parent.published_at THEN
                RAISE check_violation USING MESSAGE='Replay observation disagrees with the publication cutoff';
            END IF;
        ELSIF NOT EXISTS (
            SELECT 1 FROM market.index_total_return_1d b JOIN meta.instruments i USING (instrument_id)
            WHERE (b.instrument_id,b.version)=(NEW.instrument_id,NEW.version)
              AND (i.asset,i.exchange,i.symbol)=('index','CSI',NEW.symbol)
        ) THEN
            RAISE check_violation USING MESSAGE='Invalid benchmark identity or missing version';
        END IF;
    END IF;
    NEW.created_xid := txid_current();
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION diag.lock_replay_statement()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    PERFORM diag.lock_replay_write();
    IF TG_RELID = 'market.index_total_return_1d'::regclass THEN
        PERFORM set_config('timescaledb.enable_event_triggers','on',true);
    END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION diag.reject_sealed_replay_input()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    kind TEXT := TG_ARGV[0];
    old_iid BIGINT;
    new_iid BIGINT;
    old_key TEXT;
    new_key TEXT;
    sealed BOOLEAN;
BEGIN
    PERFORM diag.lock_replay_write();
    IF TG_OP <> 'INSERT' THEN
        old_iid := OLD.instrument_id;
        IF kind='benchmark' THEN old_key:=OLD.version;
        ELSE old_key:=OLD.raw_sha256; END IF;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        new_iid := NEW.instrument_id;
        IF kind='benchmark' THEN new_key:=NEW.version;
        ELSE new_key:=NEW.raw_sha256; END IF;
    END IF;
    CASE kind
        WHEN 'dividend' THEN
            SELECT EXISTS (
                SELECT 1 FROM diag.replay_universe_member m
                WHERE (m.instrument_id, m.dividend_raw_sha256) IN ((old_iid,old_key),(new_iid,new_key))
            ) INTO sealed;
        WHEN 'delisting' THEN
            SELECT EXISTS (
                SELECT 1 FROM diag.replay_universe_manifest m
                WHERE m.delisting_raw_sha256 IN (old_key,new_key)
            ) INTO sealed;
        WHEN 'benchmark' THEN
            SELECT EXISTS (
                SELECT 1 FROM diag.benchmark_version_binding b
                WHERE (b.instrument_id,b.version) IN ((old_iid,old_key),(new_iid,new_key))
            ) INTO sealed;
    END CASE;
    IF sealed THEN
        RAISE EXCEPTION 'Diagnostic replay input is sealed: %', kind USING ERRCODE='23514';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION diag.reject_replay_append_after_validation()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    -- 序号折叠至 int4，碰撞仅拒绝追加。
    IF EXISTS (
        SELECT 1 FROM (SELECT DISTINCT data_version_id FROM appended) a
        JOIN diag.data_publication p USING (data_version_id)
        JOIN pg_catalog.pg_locks l ON l.classid=734206110
          AND l.objid=(p.publication_seq % 2147483648)::oid
        WHERE l.pid=pg_catalog.pg_backend_pid() AND l.locktype='advisory' AND l.objsubid=2
          AND l.mode='ExclusiveLock' AND l.granted
    ) THEN
        RAISE EXCEPTION 'Diagnostic replay inputs already validated' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION diag.attach_replay_write_guards(chunk REGCLASS)
RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('CREATE OR REPLACE TRIGGER diag_00_replay_reject_truncate BEFORE TRUNCATE ON %s '
        'FOR EACH STATEMENT EXECUTE FUNCTION diag.reject_publication_change()', chunk);
END $$;

DO $$
DECLARE
    item RECORD;
    target REGCLASS;
BEGIN
    FOR item IN SELECT * FROM (VALUES
        ('diag.replay_universe_manifest', NULL),
        ('diag.replay_universe_member', NULL),
        ('diag.benchmark_version_binding', NULL),
        ('finance.dividend', 'dividend'),
        ('finance.dividend_coverage', 'dividend'),
        ('market.stock_delisting', 'delisting'),
        ('market.index_total_return_1d', 'benchmark')
    ) AS guards(relation, kind)
    LOOP
        target := item.relation::regclass;
        IF item.kind IS NULL THEN
            EXECUTE format('CREATE OR REPLACE TRIGGER diag_replay_stamp BEFORE INSERT ON %s '
                'FOR EACH ROW EXECUTE FUNCTION diag.stamp_replay_seal()', target);
            EXECUTE format('CREATE OR REPLACE TRIGGER diag_replay_append AFTER INSERT ON %s '
                'REFERENCING NEW TABLE AS appended FOR EACH STATEMENT '
                'EXECUTE FUNCTION diag.reject_replay_append_after_validation()', target);
            EXECUTE format('CREATE OR REPLACE TRIGGER diag_00_replay_reject_truncate '
                'BEFORE UPDATE OR DELETE OR TRUNCATE ON %s FOR EACH STATEMENT '
                'EXECUTE FUNCTION diag.reject_publication_change()', target);
        ELSE
            PERFORM diag.attach_replay_write_guards(target);
            EXECUTE format('CREATE OR REPLACE TRIGGER diag_replay_lock BEFORE INSERT OR UPDATE OR DELETE ON %s '
                'FOR EACH STATEMENT EXECUTE FUNCTION diag.lock_replay_statement()', target);
            EXECUTE format('CREATE OR REPLACE TRIGGER diag_replay_protect BEFORE %sUPDATE OR DELETE ON %s '
                'FOR EACH ROW EXECUTE FUNCTION diag.reject_sealed_replay_input(%L)',
                CASE WHEN item.relation='finance.dividend_coverage' THEN '' ELSE 'INSERT OR ' END,
                target, item.kind);
        END IF;
    END LOOP;
END $$;

CREATE OR REPLACE FUNCTION diag.protect_new_replay_chunk()
RETURNS EVENT_TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    PERFORM diag.attach_replay_write_guards(i.inhrelid::regclass)
    FROM pg_catalog.pg_event_trigger_ddl_commands() d
    JOIN pg_catalog.pg_inherits i ON i.inhrelid=d.objid
    WHERE d.classid='pg_catalog.pg_class'::regclass
      AND i.inhparent='market.index_total_return_1d'::regclass;
END $$;

DO $$
BEGIN
    PERFORM diag.attach_replay_write_guards(chunk)
    FROM show_chunks('market.index_total_return_1d') AS chunk;
    IF NOT EXISTS (SELECT 1 FROM pg_event_trigger WHERE evtname='diag_new_replay_chunk') THEN
        CREATE EVENT TRIGGER diag_new_replay_chunk ON ddl_command_end WHEN TAG IN ('CREATE TABLE')
            EXECUTE FUNCTION diag.protect_new_replay_chunk();
    END IF;
END $$;

CREATE OR REPLACE FUNCTION diag.benchmark_chunks_protected()
RETURNS BOOLEAN LANGUAGE SQL STABLE AS $$
    SELECT NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_inherits i
        WHERE i.inhparent='market.index_total_return_1d'::regclass AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_trigger t
            WHERE t.tgrelid=i.inhrelid AND t.tgname='diag_00_replay_reject_truncate'
              AND t.tgenabled IN ('O','A') AND t.tgtype=34 AND t.tgqual IS NULL
              AND t.tgfoid='diag.reject_publication_change()'::regprocedure
        )
    )
$$;

CREATE OR REPLACE FUNCTION diag.verify_replay_universe_seal(p_version TEXT)
RETURNS BOOLEAN LANGUAGE SQL STABLE AS $$
    WITH manifest AS (
        SELECT m.*, v.available_options->'benchmarks' AS benchmarks
        FROM diag.replay_universe_manifest m JOIN diag.data_version v USING (data_version_id)
        WHERE m.data_version_id=p_version
    ), members AS (
        SELECT * FROM diag.replay_universe_member WHERE data_version_id=p_version
    ), roots AS (
        SELECT count(*) AS covered_count, array_agg(instrument_id ORDER BY instrument_id) AS ids,
            encode(sha256(convert_to(replace(jsonb_agg(instrument_id ORDER BY instrument_id)::text,
                ', ', ','),'UTF8')),'hex') AS universe_hash,
            encode(sha256(convert_to(replace(jsonb_agg(jsonb_build_array(
                instrument_id,dividend_raw_sha256,event_count,event_digest,delist_date
            ) ORDER BY instrument_id)::text, ', ', ','),'UTF8')),'hex') AS members_hash
        FROM members
    ), expected_universe AS (
        SELECT i.instrument_id
        FROM meta.instruments i CROSS JOIN manifest m
        WHERE i.asset='stock' AND i.exchange IN ('XSHG','XSHE') AND i.list_date<=m.through_date
          AND (i.delist_date IS NULL OR i.delist_date>m.through_date)
          AND i.symbol !~ '^(900[0-9]{3}[.]SH|(200[0-9]{3}|201872)[.]SZ)$'
    ), bindings AS (
        SELECT count(*) AS bound_count, count(DISTINCT i.symbol) FILTER (
            WHERE i.asset='index' AND i.exchange='CSI' AND i.symbol=b.symbol
              AND i.symbol IN ('H00300.CSI','H00905.CSI','H00852.CSI')
        ) AS valid_count, jsonb_agg(jsonb_build_object(
            'instrument_id',b.instrument_id,'symbol',b.symbol,'version',b.version)) AS items
        FROM diag.benchmark_version_binding b JOIN meta.instruments i USING (instrument_id)
        WHERE b.data_version_id=p_version
    )
    SELECT EXISTS (
        SELECT 1 FROM manifest m CROSS JOIN roots r CROSS JOIN bindings b
        WHERE (m.covered_count,m.universe_hash,m.members_hash)=(r.covered_count,r.universe_hash,r.members_hash)
          AND m.coverage_start=DATE '2018-01-01' AND (b.bound_count,b.valid_count)=(3,3)
          AND diag.benchmark_chunks_protected()
          AND EXISTS (SELECT 1 FROM market.stock_delisting d
                      WHERE d.raw_sha256=m.delisting_raw_sha256 AND d.source='tushare')
          AND r.ids=ARRAY(SELECT instrument_id FROM expected_universe ORDER BY instrument_id)
          AND NOT EXISTS (
              SELECT 1 FROM members s
              LEFT JOIN market.stock_delisting d
                ON d.raw_sha256=m.delisting_raw_sha256 AND d.instrument_id=s.instrument_id
                AND d.source='tushare'
              CROSS JOIN LATERAL (
                  SELECT count(*) AS event_count, count(*) FILTER (WHERE source=m.dividend_source
                      AND ex_date>=m.coverage_start AND implementation_date<=m.through_date) AS valid_count,
                      encode(sha256(convert_to(COALESCE(jsonb_agg(jsonb_build_array(
                          period_end,implementation_date,record_date,ex_date,pay_date,share_listing_date,
                          trim_scale(cash_per_share)::text,trim_scale(shares_per_share)::text
                      ) ORDER BY period_end,implementation_date),'[]'::jsonb)::text,'UTF8')),'hex')
                          AS event_digest
                  FROM finance.dividend d
                  WHERE (d.instrument_id,d.raw_sha256)=(s.instrument_id,s.dividend_raw_sha256)
              ) e
              WHERE e.event_count<>s.event_count OR e.event_count<>e.valid_count
                 OR e.event_digest<>s.event_digest
                 OR d.delist_date IS DISTINCT FROM s.delist_date
          )
          AND CASE WHEN jsonb_typeof(m.benchmarks)='array'
              THEN jsonb_array_length(m.benchmarks)=b.bound_count ELSE false END
          AND m.benchmarks @> b.items AND b.items @> m.benchmarks
    )
$$;

-- 复用 057 的组成校验。
DO $$
BEGIN
    IF to_regprocedure('diag.publication_components_are_valid(text)') IS NULL THEN
        ALTER FUNCTION diag.publication_is_valid(TEXT) RENAME TO publication_components_are_valid;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION diag.publication_is_valid(p_version TEXT)
RETURNS BOOLEAN LANGUAGE SQL STABLE AS $$
 SELECT diag.publication_components_are_valid(p_version)
 AND NOT EXISTS (
    SELECT 1 FROM diag.data_version v
    WHERE v.data_version_id=p_version AND v.available_options->'replay'->>'version'='pa12-universe-v2'
      AND NOT EXISTS (
        SELECT 1 FROM diag.replay_universe_manifest m WHERE m.data_version_id=v.data_version_id
          AND m.coverage_start=DATE '2018-01-01' AND diag.benchmark_chunks_protected()
          AND v.available_options->'replay' @> jsonb_build_object(
              'covered_count',m.covered_count,'members_hash',m.members_hash,
              'universe_hash',m.universe_hash,'through_date',m.through_date,
              'coverage_start',m.coverage_start,'policy_version',m.policy_version)
          AND CASE WHEN jsonb_typeof(v.available_options->'benchmarks')='array' THEN
            jsonb_array_length(v.available_options->'benchmarks')=(
              SELECT count(*) FROM diag.benchmark_version_binding b
              WHERE b.data_version_id=v.data_version_id
            ) ELSE false END
      )
 )
$$;

CREATE OR REPLACE FUNCTION diag.validate_publication_commit()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
 IF NOT diag.publication_is_valid(NEW.data_version_id)
 OR EXISTS(SELECT 1 FROM diag.data_version_component c WHERE c.data_version_id=NEW.data_version_id
  AND (c.coverage_start>NEW.as_of_date OR c.coverage_end<NEW.as_of_date)) THEN
  RAISE EXCEPTION 'Publication components incomplete or invalid at commit' USING ERRCODE='23514';
 END IF;
 IF EXISTS (
    SELECT 1 FROM diag.data_version v WHERE v.data_version_id=NEW.data_version_id
      AND v.available_options->'replay'->>'version'='pa12-universe-v2'
 ) AND NOT diag.verify_replay_universe_seal(NEW.data_version_id) THEN
  RAISE EXCEPTION 'Diagnostic replay universe seal failed verification' USING ERRCODE='23514';
 END IF;
 PERFORM pg_advisory_xact_lock(734206110, (NEW.publication_seq % 2147483648)::int);
 RETURN NULL;
END $$;

COMMENT ON TABLE diag.replay_universe_manifest IS '沪深 A 股回放封存。';
COMMENT ON COLUMN diag.replay_universe_manifest.data_version_id IS '发布 ID。';
COMMENT ON COLUMN diag.replay_universe_manifest.previous_data_version_id IS '上版发布 ID。';
COMMENT ON COLUMN diag.replay_universe_manifest.policy_version IS '切片政策版本。';
COMMENT ON COLUMN diag.replay_universe_manifest.dividend_source IS '分红来源。';
COMMENT ON COLUMN diag.replay_universe_manifest.coverage_start IS '覆盖起点。';
COMMENT ON COLUMN diag.replay_universe_manifest.through_date IS '实施公告截止日。';
COMMENT ON COLUMN diag.replay_universe_manifest.batch_observed_at IS '采集完成时间。';
COMMENT ON COLUMN diag.replay_universe_manifest.universe_hash IS '标的清单 SHA-256。';
COMMENT ON COLUMN diag.replay_universe_manifest.members_hash IS '逐股绑定 SHA-256。';
COMMENT ON COLUMN diag.replay_universe_manifest.dividend_batch_sha256 IS '批次 SHA-256。';
COMMENT ON COLUMN diag.replay_universe_manifest.delisting_raw_sha256 IS '退市原件 SHA-256。';
COMMENT ON COLUMN diag.replay_universe_manifest.delisting_receipt_sha256 IS '退市凭据 SHA-256。';
COMMENT ON COLUMN diag.replay_universe_manifest.covered_count IS '覆盖股数，含零事件。';
COMMENT ON COLUMN diag.replay_universe_manifest.created_xid IS '创建事务 ID。';

COMMENT ON TABLE diag.replay_universe_member IS '逐股分红及退市绑定。';
COMMENT ON COLUMN diag.replay_universe_member.data_version_id IS '回放封存 ID。';
COMMENT ON COLUMN diag.replay_universe_member.instrument_id IS '沪深 A 股标的 ID。';
COMMENT ON COLUMN diag.replay_universe_member.dividend_raw_sha256 IS '逐股分红送转切片 SHA-256。';
COMMENT ON COLUMN diag.replay_universe_member.event_count IS '切片事件数，允许零。';
COMMENT ON COLUMN diag.replay_universe_member.event_digest IS '事件 SHA-256。';
COMMENT ON COLUMN diag.replay_universe_member.delist_date IS '名录退市日期，无记录为空。';
COMMENT ON COLUMN diag.replay_universe_member.created_xid IS '创建事务 ID。';

COMMENT ON TABLE diag.benchmark_version_binding IS '全收益基准封存版本。';
COMMENT ON COLUMN diag.benchmark_version_binding.data_version_id IS '发布 ID。';
COMMENT ON COLUMN diag.benchmark_version_binding.instrument_id IS '全收益指数 ID。';
COMMENT ON COLUMN diag.benchmark_version_binding.symbol IS '指数代码。';
COMMENT ON COLUMN diag.benchmark_version_binding.version IS '全版日简单收益 SHA-256。';
COMMENT ON COLUMN diag.benchmark_version_binding.created_xid IS '创建事务 ID。';

COMMENT ON COLUMN finance.dividend.raw_sha256 IS '原件或米筐切片 SHA-256。';
COMMENT ON COLUMN finance.dividend_coverage.raw_sha256 IS '原件或米筐切片摘要。';

COMMENT ON FUNCTION diag.lock_replay_write() IS '校验隔离级别并取写锁。';
COMMENT ON FUNCTION diag.stamp_replay_seal() IS '验父记录并写入事务 ID。';
COMMENT ON FUNCTION diag.lock_replay_statement() IS '建立写屏障并开启 chunk 事件。';
COMMENT ON FUNCTION diag.reject_sealed_replay_input() IS '检查旧键、新键是否封存。';
COMMENT ON FUNCTION diag.attach_replay_write_guards(REGCLASS) IS '禁止截断。';
COMMENT ON FUNCTION diag.protect_new_replay_chunk() IS '保护新建基准分块。';
COMMENT ON FUNCTION diag.verify_replay_universe_seal(TEXT) IS '核对回放封存。';
COMMENT ON FUNCTION diag.publication_components_are_valid(TEXT) IS '既有发布组成校验。';
COMMENT ON FUNCTION diag.publication_is_valid(TEXT) IS '校验发布组成及回放封存。';
COMMENT ON FUNCTION diag.validate_publication_commit() IS '发布提交前验封。';

COMMENT ON FUNCTION diag.benchmark_chunks_protected() IS '校验分块截断保护。';
COMMENT ON FUNCTION diag.reject_replay_append_after_validation() IS '拒绝验封后追加。';
