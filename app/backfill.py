"""分批回填。

状态机（进度表只跟踪**未迁单**）：pending -> processing -> 移出表 / failed
  * 认领与物化分开事务：每张运单独立提交，批内单张失败不影响其他运单；
  * 物化复用 services.materialize_locked：明细已存在则跳过，且该单会被移出进度表，
    因此在线改箱过的运单不会被旧字符串覆盖，已迁单也不会回流进进度表；
  * 完成量以明细表 waybills 的已提交行为准，进度表只留 pending/processing/failed，
    进度接口的完成/未完成计数在同一只读快照里取，口径一致；
  * 后台线程只做"不断跑小批次"，进程重启后 init_db 回收 processing 即可继续。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from .config import settings
from .database import get_conn, transaction, write_lock
from .services import WaybillNotFound, materialize_locked


def seed_pending() -> int:
    """把旧库中既未登记进度、又没有明细的运单登记为 pending。返回新增条数。

    已有明细（已迁单）的旧库运单不会再被写回进度表——即使它是"下次从旧库补登"
    时才第一次出现的单号。
    """
    inserted = 0
    with write_lock, get_conn() as conn, transaction(conn):
        rows = conn.execute(
            "SELECT l.code FROM legacy.legacy_waybills l "
            "WHERE NOT EXISTS (SELECT 1 FROM backfill_state s WHERE s.waybill_code = l.code) "
            "AND NOT EXISTS (SELECT 1 FROM waybills w WHERE w.code = l.code)"
        ).fetchall()
        for row in rows:
            conn.execute(
                "INSERT INTO backfill_state(waybill_code, state) VALUES (?, 'pending')",
                (row["code"],),
            )
            inserted += 1
    return inserted


def claim_batch(batch_size: int) -> list[str]:
    """认领一批 pending，置为 processing；返回运单号列表。"""
    with write_lock, get_conn() as conn, transaction(conn):
        rows = conn.execute(
            "SELECT waybill_code FROM backfill_state WHERE state='pending' "
            "ORDER BY waybill_code LIMIT ?",
            (batch_size,),
        ).fetchall()
        codes = [r["waybill_code"] for r in rows]
        conn.executemany(
            "UPDATE backfill_state SET state='processing', updated_at=datetime('now') "
            "WHERE waybill_code = ?",
            [(c,) for c in codes],
        )
    return codes


def _mark_failed(code: str, error: str) -> bool:
    """把仍未迁移的认领单标记为 failed。

    返回 True 表示落了 failed；False 表示该单明细已提交（被扫描端/其他路径抢先
    物化），此时**绝不**把已迁单写回进度表——先前认领的回填晚报失败也不行。
    """
    with write_lock, get_conn() as conn, transaction(conn):
        existing = conn.execute(
            "SELECT 1 FROM waybills WHERE code = ?", (code,)
        ).fetchone()
        if existing is not None:
            # 已迁单：清掉可能残留的 processing 行后直接返回，不写 failed
            conn.execute(
                "DELETE FROM backfill_state WHERE waybill_code = ?", (code,)
            )
            return False
        cur = conn.execute(
            "UPDATE backfill_state SET state='failed', error=?, "
            "updated_at=datetime('now') WHERE waybill_code=?",
            (error[:500], code),
        )
        if cur.rowcount == 0:
            # 进度行已不在（例如被物化事务顺带删除），同样不能凭空插回
            return False
        return True


def run_batch(batch_size: int) -> dict[str, Any]:
    """跑一批回填。每张运单独立事务，互不拖累。"""
    if batch_size <= 0:
        raise ValueError("batch_size 必须为正整数")
    seed_pending()
    codes = claim_batch(batch_size)

    materialized = 0
    skipped = 0
    failed = 0
    for code in codes:
        try:
            with write_lock, get_conn() as conn, transaction(conn):
                created = materialize_locked(conn, code)
            if created:
                materialized += 1
            else:
                skipped += 1
        except WaybillNotFound:
            # 旧库与新库都没有：只有在确认明细不存在时才会真正落 failed
            if _mark_failed(code, "旧库与新库均不存在该运单"):
                failed += 1
        except Exception as exc:  # 单张失败落 failed，批次继续
            if _mark_failed(code, f"{type(exc).__name__}: {exc}"):
                failed += 1

    status = get_status()
    return {
        "claimed": len(codes),
        "materialized": materialized,
        "skipped_already_materialized": skipped,
        "failed": failed,
        "done_total": status["done"],
        "pending_total": status["pending"],
        "processed_codes": codes,
        "finished": status["pending"] == 0 and status["processing"] == 0,
    }


def retry_failed() -> int:
    """把 failed 重新置回 pending，下一批继续尝试。"""
    with write_lock, get_conn() as conn, transaction(conn):
        # 双保险：failed 行本就只对应未迁单，这里再排除一次已有明细的单
        cur = conn.execute(
            "UPDATE backfill_state SET state='pending', error=NULL, "
            "updated_at=datetime('now') WHERE state='failed' "
            "AND NOT EXISTS (SELECT 1 FROM waybills w WHERE w.code = backfill_state.waybill_code)"
        )
        return cur.rowcount


def get_status() -> dict[str, int]:
    """进度计数：完成与未完成来自同一只读快照，口径天然一致。

    - pending/processing/failed 来自进度表（只存未迁单）；
    - done 来自明细表 waybills 的已提交行（扫描端先物化的单提交后立即计入）；
    - total_known = 已迁 + 未迁，和旧版字段含义保持一致。
    """
    with get_conn() as conn:
        # 单条只读事务：所有计数读同一个快照，不会出现"明细已提交但进度还没更新"的撕裂读数
        conn.execute("BEGIN")
        try:
            counts = {
                r["state"]: r["n"]
                for r in conn.execute(
                    "SELECT state, COUNT(*) AS n FROM backfill_state GROUP BY state"
                ).fetchall()
            }
            done = conn.execute("SELECT COUNT(*) AS n FROM waybills").fetchone()["n"]
            legacy_total = conn.execute(
                "SELECT COUNT(*) AS n FROM legacy.legacy_waybills"
            ).fetchone()["n"]
        finally:
            conn.execute("ROLLBACK")
    pending = counts.get("pending", 0)
    processing = counts.get("processing", 0)
    failed = counts.get("failed", 0)
    return {
        "pending": pending,
        "processing": processing,
        "done": done,
        "failed": failed,
        "total_known": pending + processing + failed + done,
        "legacy_total": legacy_total,
        "background_running": int(_runner.running),
    }


class BackfillRunner:
    """后台回填线程：循环跑小批次，直到没有 pending 或收到停止信号。"""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.running = False
        self._lock = threading.Lock()

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return False
            self._stop.clear()
            self.running = True
            self._thread = threading.Thread(
                target=self._loop, name="backfill-runner", daemon=True
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        with self._lock:
            if not self.running:
                return False
            self._stop.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        with self._lock:
            self.running = False
        return True

    def _loop(self) -> None:
        try:
            seed_pending()
            while not self._stop.is_set():
                result = run_batch(settings.backfill_batch_size)
                if result["finished"]:
                    break
                # 分批之间可中断地停顿，给在线改箱让出写窗口
                if self._stop.wait(settings.backfill_interval_seconds):
                    break
        finally:
            self.running = False


_runner = BackfillRunner()


def start_runner() -> bool:
    """启动后台自动回填；已在运行时返回 False。"""
    return _runner.start()


def stop_runner() -> bool:
    """停止后台自动回填；未在运行时返回 False。已落盘批次不受影响。"""
    return _runner.stop()


def runner_is_running() -> bool:
    return _runner.running
