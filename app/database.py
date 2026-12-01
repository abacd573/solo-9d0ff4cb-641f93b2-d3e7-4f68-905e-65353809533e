"""SQLite 连接管理、建表与旧库只读挂载。

写路径统一使用：
  * 进程内可重入写锁 ``write_lock`` 串行化所有写事务（FastAPI 同步端点在线程池执行）；
  * ``BEGIN IMMEDIATE`` 立即拿到保留锁，避免多连接写冲突；
  * WAL + busy_timeout 让读不阻塞写、写不阻塞读。
旧库以 ``mode=ro`` 只读 URI  ATTACH，本服务对旧库不可能产生写操作。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator
from urllib.request import pathname2url

from .config import settings

# 串行化进程内所有写事务（可重入，便于 service 与 backfill 嵌套调用同一套写法）
write_lock = threading.RLock()


def _connect_main() -> sqlite3.Connection:
    # autocommit 模式（isolation_level=None）：事务边界完全由我们手工控制，
    # 避免 Python sqlite3 在 ATTACH/DDL 场景下隐式开启事务带来的混乱。
    conn = sqlite3.connect(
        settings.boxes_db_path,
        isolation_level=None,
        check_same_thread=False,
        timeout=5.0,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def attach_legacy(conn: sqlite3.Connection) -> None:
    """把旧库以只读方式挂到当前连接，别名 legacy。"""
    # pathname2url 处理空格、中文等特殊字符，mode=ro 保证任何写操作都被 SQLite 拒绝
    uri = "file:%s?mode=ro" % pathname2url(settings.legacy_db_path)
    conn.execute("ATTACH DATABASE ? AS legacy", (uri,))


def init_db() -> None:
    """新库建表，并完成进度表升级与崩溃回收。

    进度表 ``backfill_state`` 只跟踪**未迁单**（pending/processing/failed）：
      * 存量库升级：旧版四态表（含 done）重建为三态表，已有明细的单一律清出进度表；
      * 重启回收：残留 processing 回到 pending，物化幂等可续跑。
    完成量不再落在进度表，而由明细表 ``waybills`` 的已提交行统计。
    """
    conn = _connect_main()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS waybills (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                code       TEXT NOT NULL UNIQUE,
                revision   INTEGER NOT NULL DEFAULT 1,
                materialized_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS waybill_boxes (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                waybill_id INTEGER NOT NULL REFERENCES waybills(id) ON DELETE CASCADE,
                box_no     TEXT NOT NULL,
                position   INTEGER NOT NULL,
                UNIQUE(waybill_id, box_no),
                UNIQUE(waybill_id, position)
            );

            CREATE INDEX IF NOT EXISTS idx_waybill_boxes_waybill
                ON waybill_boxes(waybill_id);

            CREATE TABLE IF NOT EXISTS backfill_state (
                waybill_code TEXT PRIMARY KEY,
                state        TEXT NOT NULL CHECK (state IN ('pending','processing','failed')),
                error        TEXT,
                updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_backfill_state_state
                ON backfill_state(state);
            """
        )
        # 升级与回收放进同一个立即事务，要么全部生效要么全部回滚。
        # 注意：不能用 executescript 做重建——它会先隐式提交当前事务。
        conn.execute("BEGIN IMMEDIATE")
        try:
            schema_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' "
                "AND name='backfill_state'"
            ).fetchone()
            schema_sql = schema_row["sql"] if schema_row else ""
            if "'done'" in schema_sql:
                # 旧版四态表升级：先把已有明细（已迁单）的进度记录清掉，
                # 再把表重建为只含 pending/processing/failed 的三态表。
                conn.execute(
                    "DELETE FROM backfill_state WHERE waybill_code IN "
                    "(SELECT code FROM waybills)"
                )
                conn.execute(
                    """
                    CREATE TABLE backfill_state_new (
                        waybill_code TEXT PRIMARY KEY,
                        state        TEXT NOT NULL CHECK (state IN ('pending','processing','failed')),
                        error        TEXT,
                        updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO backfill_state_new(waybill_code, state, error, updated_at) "
                    "SELECT waybill_code, state, error, updated_at FROM backfill_state "
                    "WHERE state IN ('pending','processing','failed')"
                )
                conn.execute("DROP TABLE backfill_state")
                conn.execute("ALTER TABLE backfill_state_new RENAME TO backfill_state")
                conn.execute(
                    "CREATE INDEX idx_backfill_state_state ON backfill_state(state)"
                )
            else:
                # 新结构下的自愈清理：只要明细已提交，进度表就不该再留该单
                conn.execute(
                    "DELETE FROM backfill_state WHERE waybill_code IN "
                    "(SELECT code FROM waybills)"
                )
            # 重启续跑：没有正常跑完的批次重新回到待处理（物化本身幂等，重做无副作用）
            conn.execute(
                "UPDATE backfill_state SET state='pending', error=NULL, "
                "updated_at=datetime('now') WHERE state='processing'"
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """打开一个带旧库只读 ATTACH 的连接。"""
    conn = _connect_main()
    try:
        attach_legacy(conn)
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式立即事务：拿到写锁后再开始，提交/回滚由上下文负责。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
