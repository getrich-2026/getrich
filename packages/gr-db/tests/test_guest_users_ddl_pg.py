"""069 的中文注释、存量升级与幂等性。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import LiteralString, cast
from uuid import uuid4

import psycopg
import pytest
from gr_data.config import load_postgres, make_pg_dsn
from gr_db import POSTGRES_DDL_DIR, migrate_postgres
from gr_db.ddl_lint import comment_violations
from gr_tools.config import load_environment
from psycopg import sql


GUEST_DDL = POSTGRES_DDL_DIR / "069_guest_users.sql"


def test_guest_comments() -> None:
    assert comment_violations([GUEST_DDL], POSTGRES_DDL_DIR) == []


@pytest.mark.integration
@pytest.mark.skipif(os.getenv("GETRICH_TEST_PG") != "1", reason="requires isolated PG 18")
def test_guest_users_upgrade_and_replay(tmp_path: Path) -> None:
    """只在随机库执行 068 → 069，确认历史行、列约束、部分索引与重复执行。"""
    dsn = make_pg_dsn(load_postgres(load_environment()))
    name = f"getrich_guest_ddl_{uuid4().hex}"
    identifier = sql.Identifier(name)
    try:
        admin = psycopg.connect(dsn, dbname="postgres", autocommit=True)
    except psycopg.OperationalError:
        pytest.fail("unable to connect to PG for isolated 069 tests", pytrace=False)
    with admin:
        assert admin.info.server_version // 10000 == 18
        admin.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
        try:
            with psycopg.connect(dsn, dbname=name) as conn:
                for path in POSTGRES_DDL_DIR.glob("*.sql"):
                    if path.name < GUEST_DDL.name:
                        (tmp_path / path.name).symlink_to(path)
                migrate_postgres(conn, directory=tmp_path)
                conn.execute(
                    "INSERT INTO app.users (email, password) VALUES ('old@example.org', '!')"
                )
                conn.commit()
                (tmp_path / GUEST_DDL.name).symlink_to(GUEST_DDL)
                plan = migrate_postgres(conn, directory=tmp_path)
                assert [m.name for m in plan.migrations] == [GUEST_DDL.name]
                conn.execute(
                    "INSERT INTO app.users (email, password) VALUES ('new@example.org', '!')"
                )
                conn.execute(
                    "INSERT INTO app.users (email, password, is_guest) "
                    "VALUES ('guest@example.org', '!', TRUE)"
                )
                conn.execute(cast(LiteralString, GUEST_DDL.read_text(encoding="utf-8")))
                rows = conn.execute(
                    "SELECT email, is_internal, is_guest FROM app.users ORDER BY email"
                ).fetchall()
                assert rows == [
                    ("demo@getrich.io", True, False),
                    ("guest@example.org", False, True),
                    ("new@example.org", False, False),
                    ("old@example.org", False, False),
                ]
                assert conn.execute(
                    """SELECT data_type, is_nullable FROM information_schema.columns
                       WHERE table_schema='app' AND table_name='users' AND column_name='is_guest'"""
                ).fetchone() == ("boolean", "NO")
                assert conn.execute(
                    """SELECT pg_catalog.pg_get_indexdef(indexrelid, 1, TRUE),
                              pg_catalog.pg_get_expr(indpred, indrelid)
                       FROM pg_catalog.pg_index
                       WHERE indexrelid='app.idx_users_is_guest'::regclass
                         AND indrelid='app.users'::regclass AND indisvalid"""
                ).fetchone() == ("id", "(is_guest = true)")
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(identifier))
