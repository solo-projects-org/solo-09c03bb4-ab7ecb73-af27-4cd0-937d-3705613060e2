"""SQLite 存取层:连接管理、建表与轻量迁移。"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS grids (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS exposures (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id      INTEGER NOT NULL REFERENCES grids (id),
    label        TEXT NOT NULL,
    canonical_id INTEGER REFERENCES exposures (id),
    UNIQUE (grid_id, label)
);

CREATE INDEX IF NOT EXISTS idx_exposures_canonical ON exposures (canonical_id);

CREATE TABLE IF NOT EXISTS images (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id  INTEGER NOT NULL REFERENCES grids (id),
    name     TEXT NOT NULL,
    kind     TEXT NOT NULL CHECK (kind IN ('original', 'stack')),
    readable INTEGER NOT NULL DEFAULT 1,
    UNIQUE (grid_id, name)
);

CREATE TABLE IF NOT EXISTS image_weights (
    image_id    INTEGER NOT NULL REFERENCES images (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    weight      INTEGER NOT NULL CHECK (weight != 0),
    PRIMARY KEY (image_id, exposure_id)
);

CREATE INDEX IF NOT EXISTS idx_image_weights_exposure ON image_weights (exposure_id);

CREATE TABLE IF NOT EXISTS plans (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id      INTEGER NOT NULL REFERENCES grids (id),
    old_image_id INTEGER NOT NULL REFERENCES images (id),
    status       TEXT NOT NULL DEFAULT 'computed'
                 CHECK (status IN ('computed', 'issued', 'invalidated')),
    created_at   TEXT NOT NULL,
    issued_at    TEXT
);

CREATE TABLE IF NOT EXISTS plan_bad_exposures (
    plan_id     INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    label       TEXT NOT NULL,
    PRIMARY KEY (plan_id, exposure_id)
);

-- 试算时刻的目标权重快照(按当时的保留标签),保证已签发方案不随归并改写
CREATE TABLE IF NOT EXISTS plan_target_weights (
    plan_id     INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    label       TEXT NOT NULL,
    weight      INTEGER NOT NULL CHECK (weight != 0),
    PRIMARY KEY (plan_id, exposure_id)
);

CREATE TABLE IF NOT EXISTS plan_terms (
    plan_id  INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL REFERENCES images (id),
    num      INTEGER NOT NULL,
    den      INTEGER NOT NULL CHECK (den > 0),
    PRIMARY KEY (plan_id, image_id)
);
"""


def database_path() -> str:
    return os.environ.get("DATABASE_PATH", "app.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(database_path(), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def db_session(immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """事务性会话:正常退出提交,异常回滚,始终关闭连接。

    每个请求一个连接 / 一个事务:归并在单事务内完成,并发请求要么看到
    归并前的完整状态,要么看到归并后的完整状态,不存在中间态。

    immediate=True 时以 BEGIN IMMEDIATE 开启事务,在起点即获取 RESERVED 写锁,
    把"读归属→改写归属"类并发写请求串行化,避免互逆归并产生 canonical 环;
    锁竞争由 busy_timeout 等待,超时抛 OperationalError(500)而非产生脏状态。
    """
    conn = connect()
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate(conn: sqlite3.Connection) -> None:
    """对早期版本库做就地迁移(仅追加,不删除任何历史数据)。"""
    # 1) exposures.canonical_id:根曝光为 NULL,被归并的标签指向保留曝光
    if "canonical_id" not in _table_columns(conn, "exposures"):
        conn.execute(
            "ALTER TABLE exposures ADD COLUMN canonical_id INTEGER REFERENCES exposures (id)"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_exposures_canonical ON exposures (canonical_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_image_weights_exposure ON image_weights (exposure_id)"
    )

    # 2) plan_bad_exposures 增加试算时刻标签快照列
    if "label" not in _table_columns(conn, "plan_bad_exposures"):
        conn.execute("ALTER TABLE plan_bad_exposures ADD COLUMN label TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            UPDATE plan_bad_exposures SET label = (
                SELECT e.label FROM exposures e WHERE e.id = plan_bad_exposures.exposure_id
            )
            """
        )

    # 3) 目标权重快照表(早期库没有历史快照,仅新建;迁移前的旧方案按空快照返回)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS plan_target_weights (
            plan_id     INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
            exposure_id INTEGER NOT NULL REFERENCES exposures (id),
            label       TEXT NOT NULL,
            weight      INTEGER NOT NULL CHECK (weight != 0),
            PRIMARY KEY (plan_id, exposure_id)
        )
        """
    )

    # 4) plans.status 增加 invalidated:SQLite 不能直接改 CHECK,需重建表
    if not _table_exists(conn, "plans"):
        return  # 全新库,由 SCHEMA 直接建出新表
    statuses = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT status FROM plans"
        ).fetchall()
    }
    if "invalidated" in statuses:
        return  # 已是新表结构
    conn.execute(
        """
        CREATE TABLE plans_new (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            grid_id      INTEGER NOT NULL REFERENCES grids (id),
            old_image_id INTEGER NOT NULL REFERENCES images (id),
            status       TEXT NOT NULL DEFAULT 'computed'
                         CHECK (status IN ('computed', 'issued', 'invalidated')),
            created_at   TEXT NOT NULL,
            issued_at    TEXT
        )
        """
    )
    conn.execute(
        """
        INSERT INTO plans_new (id, grid_id, old_image_id, status, created_at, issued_at)
        SELECT id, grid_id, old_image_id, status, created_at, issued_at FROM plans
        """
    )
    conn.execute("DROP TABLE plans")
    conn.execute("ALTER TABLE plans_new RENAME TO plans")


def init_db() -> None:
    path = database_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # 迁移需要操作 PRAGMA foreign_keys,用自动提交连接单独执行
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        if _table_exists(conn, "grids"):
            # 已有库:在单事务内做就地迁移(仅追加,不删除历史数据)
            conn.execute("BEGIN")
            try:
                _migrate(conn)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            conn.execute("PRAGMA foreign_keys = ON")
            rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            if rows:
                raise RuntimeError(f"数据库迁移后外键检查失败: {rows[:5]}")
        # 全新库直接建新表;老库上 IF NOT EXISTS 全部为幂等空操作
        conn.executescript(SCHEMA)
    finally:
        conn.close()
