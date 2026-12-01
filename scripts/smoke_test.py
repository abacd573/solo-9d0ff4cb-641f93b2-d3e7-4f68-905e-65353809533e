"""端到端冒烟自测（独立临时数据目录，跑完即弃）。

覆盖需求中的硬场景：
  A. 分批回填 + 两端同修订同箱号
  B. 回填与改箱交错：改箱不等整批、已删箱号不被回填写回
  C. 旧端过期提交：409、当前箱号保留、拿新修订号重试成功
  D. 重启续跑：processing 回收、进度不丢
  E. 后台回填线程与在线改箱并发不冲突

用法： PYTHONPATH=.pydeps python3 scripts/smoke_test.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPS = os.path.join(ROOT, ".pydeps")
for p in (DEPS, ROOT):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((PASS if cond else FAIL, name, detail))
    print(f"[{PASS if cond else FAIL}] {name}" + (f" -- {detail}" if detail else ""))
    if not cond:
        raise AssertionError(f"{name}: {detail}")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="waybill-smoke-")
    legacy_path = os.path.join(tmp, "legacy.db")
    boxes_path = os.path.join(tmp, "boxes.db")

    # ---- 播种旧库样例（含空串、空白、重复） ----
    sample = [
        ("WB0001", "BOX-A1,BOX-A2,BOX-A3", 1),
        ("WB0002", " BOX-B1 ,BOX-B2,BOX-B3", 2),
        ("WB0003", "", 1),
        ("WB0004", "BOX-D1,BOX-D1,BOX-D2", 1),
        ("WB0005", "BOX-E1,BOX-E2,BOX-E3,BOX-E4,BOX-E5", 3),
        ("WB0006", "BOX-F1,BOX-F2", 1),
    ]
    conn = sqlite3.connect(legacy_path)
    conn.execute(
        "CREATE TABLE legacy_waybills (code TEXT PRIMARY KEY, boxes_csv TEXT, revision INTEGER)"
    )
    conn.executemany("INSERT INTO legacy_waybills VALUES (?,?,?)", sample)
    conn.commit()
    conn.close()

    os.environ["LEGACY_DB_PATH"] = legacy_path
    os.environ["BOXES_DB_PATH"] = boxes_path
    os.environ["BACKFILL_BATCH_SIZE"] = "2"
    os.environ["BACKFILL_INTERVAL"] = "0.05"

    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app
    from app.database import init_db
    from app import backfill

    # 环境变量在 settings 实例化前已就绪（本进程首次导入）
    check("配置指向临时库", settings.legacy_db_path == legacy_path)

    with TestClient(app) as c:
        # ---- A. 迁移前读视图 + 分批回填 ----
        v = c.get("/api/legacy/waybills/WB0001").json()
        check("A1 迁移前读旧字符串", v["source"] == "legacy_string" and v["boxes"] == ["BOX-A1", "BOX-A2", "BOX-A3"])
        check("A2 空串与重复箱号处理",
              c.get("/api/legacy/waybills/WB0003").json()["boxes"] == []
              and c.get("/api/legacy/waybills/WB0004").json()["boxes"] == ["BOX-D1", "BOX-D2"])

        b = c.post("/api/admin/backfill/run?batch_size=2").json()
        check("A3 首批认领2张", b["claimed"] == 2 and b["materialized"] == 2, str(b["processed_codes"]))

        lv = c.get("/api/legacy/waybills/WB0001").json()
        sv = c.get("/api/scan/waybills/WB0001").json()
        check("A4 两端同修订同箱号", lv == sv and lv["revision"] == 1 and lv["source"] == "detail")

        # ---- B. 回填与改箱交错 ----
        # WB0005 仍 pending，扫描端先删后增（即时物化），不等任何批次结束
        c.delete("/api/scan/waybills/WB0005/boxes/BOX-E3")
        c.post("/api/scan/waybills/WB0005/boxes", json={"box_no": "BOX-E9"})
        w5 = c.get("/api/scan/waybills/WB0005").json()
        check("B1 改箱即时生效（不等整批）",
              w5["boxes"] == ["BOX-E1", "BOX-E2", "BOX-E4", "BOX-E5", "BOX-E9"] and w5["revision"] == 5)

        c.post("/api/admin/backfill/run?batch_size=10")
        w5b = c.get("/api/scan/waybills/WB0005").json()
        check("B2 回填后已删箱号不复活",
              "BOX-E3" not in w5b["boxes"] and "BOX-E9" in w5b["boxes"] and w5b["revision"] == 5)
        st = c.get("/api/admin/backfill/status").json()
        check("B3 全部回填完成", st["done"] == 6 and st["pending"] == 0, str(st))

        # ---- C. 过期提交 ----
        first = c.get("/api/legacy/waybills/WB0002").json()
        c.post("/api/scan/waybills/WB0002/boxes", json={"box_no": "BOX-LATE"})
        r = c.put("/api/legacy/waybills/WB0002/boxes",
                  json={"expected_revision": first["revision"], "boxes": ["STALE"]})
        check("C1 过期提交返回409", r.status_code == 409, str(r.json()))
        body = r.json()
        check("C2 409带回当前修订号与当前箱号",
              body["current_revision"] == 3 and "BOX-LATE" in body["current_boxes"]
              and "STALE" not in body["current_boxes"])
        now = c.get("/api/legacy/waybills/WB0002").json()
        check("C3 当前箱号原样保留", now["revision"] == 3 and "STALE" not in now["boxes"])
        r2 = c.put("/api/legacy/waybills/WB0002/boxes",
                   json={"expected_revision": now["revision"], "boxes": ["FINAL-1", "FINAL-2"]})
        check("C4 新修订号重试成功",
              r2.status_code == 200 and r2.json()["boxes"] == ["FINAL-1", "FINAL-2"]
              and r2.json()["revision"] == 4)

        # ---- D. 重启续跑 ----
        # 造一个全新的部分回填现场：新库只回填 3 张，并把一张置 processing 模拟崩溃
        boxes2 = os.path.join(tmp, "boxes2.db")
        os.environ["BOXES_DB_PATH"] = boxes2
        object.__setattr__(settings, "boxes_db_path", boxes2)
        init_db()
        backfill.seed_pending()
        c.post("/api/admin/backfill/run?batch_size=3")
        with sqlite3.connect(boxes2) as cc:
            cc.execute("UPDATE backfill_state SET state='processing' WHERE waybill_code='WB0004'")
            cc.commit()
        # 模拟进程重启：再跑一次 init_db
        init_db()
        with sqlite3.connect(boxes2) as cc:
            state = cc.execute(
                "SELECT state FROM backfill_state WHERE waybill_code='WB0004'"
            ).fetchone()[0]
        check("D1 残留processing回收为pending", state == "pending")
        rest = c.post("/api/admin/backfill/run?batch_size=10").json()
        check("D2 重启后续跑完成", rest["finished"] and rest["done_total"] == 6, str(rest))
        check("D3 明细与旧端视图一致",
              c.get("/api/legacy/waybills/WB0004").json()["boxes"] == ["BOX-D1", "BOX-D2"])

        # ---- E. 后台线程并发（新数据目录重新演示） ----
        boxes3 = os.path.join(tmp, "boxes3.db")
        os.environ["BOXES_DB_PATH"] = boxes3
        object.__setattr__(settings, "boxes_db_path", boxes3)
        init_db()
        backfill.seed_pending()
        started = c.post("/api/admin/backfill/start").json()
        check("E1 后台回填启动", started["started"] is True)
        # 回填进行中不断发起在线改箱
        for i in range(10):
            c.post("/api/scan/waybills/WB0006/boxes", json={"box_no": f"BOX-LIVE-{i}"})
        c.post("/api/admin/backfill/stop")
        mid_st = c.get("/api/admin/backfill/status").json()
        # stop 是可中断的：剩余 pending 不丢，手动补跑即可续完
        c.post("/api/admin/backfill/run?batch_size=10")
        final_st = c.get("/api/admin/backfill/status").json()
        w6 = c.get("/api/scan/waybills/WB0006").json()
        check("E2 并发无冲突，停止后可续跑且在线箱号全在",
              final_st["done"] == 6 and final_st["pending"] == 0
              and all(f"BOX-LIVE-{i}" in w6["boxes"] for i in range(10)),
              f"mid={mid_st}, final={final_st}, w6_rev={w6['revision']}")

        # ---- F. 进度表只存未迁单（新口径）----
        boxes4 = os.path.join(tmp, "boxes4.db")
        os.environ["BOXES_DB_PATH"] = boxes4
        object.__setattr__(settings, "boxes_db_path", boxes4)
        init_db()
        backfill.seed_pending()

        # F1 物化回滚：未物化运单的过期提交，明细与进度行清理一起回滚，仍是未完成
        r = c.put("/api/legacy/waybills/WB0006/boxes",
                  json={"expected_revision": 999, "boxes": ["X"]})
        check("F1 过期提交409且明细回滚", r.status_code == 409)
        st = c.get("/api/admin/backfill/status").json()
        with sqlite3.connect(boxes4) as cc:
            wb_n = cc.execute("SELECT COUNT(*) FROM waybills").fetchone()[0]
            row = cc.execute(
                "SELECT state FROM backfill_state WHERE waybill_code='WB0006'"
            ).fetchone()
        check("F2 回滚后该单仍未完成", wb_n == 0 and row == ("pending",) and st["done"] == 0,
              f"wb_n={wb_n}, row={row}, st={st}")

        # F3 扫描端先物化：提交后立即算完成，且进度表不留行
        c.delete("/api/scan/waybills/WB0005/boxes/BOX-E3")
        st = c.get("/api/admin/backfill/status").json()
        with sqlite3.connect(boxes4) as cc:
            row = cc.execute(
                "SELECT COUNT(*) FROM backfill_state WHERE waybill_code='WB0005'"
            ).fetchone()[0]
        check("F3 扫描写入提交即完成", st["done"] == 1 and st["pending"] == 5 and row == 0, str(st))

        # F4 先前认领的回填晚报失败：单已迁成明细，failed 不能写回
        with sqlite3.connect(boxes4) as cc:
            cc.execute(
                "UPDATE backfill_state SET state='processing' WHERE waybill_code='WB0004'"
            )
            cc.commit()
        c.post("/api/scan/waybills/WB0004/boxes", json={"box_no": "BOX-D9"})
        marked = backfill._mark_failed("WB0004", "late failure after commit")
        with sqlite3.connect(boxes4) as cc:
            row = cc.execute(
                "SELECT state FROM backfill_state WHERE waybill_code='WB0004'"
            ).fetchone()
        check("F4 晚报失败不回流已迁单", marked is False and row is None
              and c.get("/api/admin/backfill/status").json()["failed"] == 0)

        # F5 旧库补登待办：只登记没有明细的新单，已迁单不回流
        with sqlite3.connect(legacy_path) as cc:
            cc.execute(
                "INSERT INTO legacy_waybills(code, boxes_csv, revision) "
                "VALUES ('WB0007', 'BOX-K1,BOX-K2', 1)"
            )
            cc.commit()
        inserted = backfill.seed_pending()
        with sqlite3.connect(boxes4) as cc:
            rows = {r[0]: r[1] for r in cc.execute(
                "SELECT waybill_code, state FROM backfill_state").fetchall()}
        check("F5 补登只加未迁新单", inserted == 1 and rows.get("WB0007") == "pending"
              and "WB0005" not in rows and "WB0004" not in rows, str(rows))

        # F6 跑完后进度表清空，完成数全部来自明细表，计数同口径
        rest = c.post("/api/admin/backfill/run?batch_size=50").json()
        with sqlite3.connect(boxes4) as cc:
            open_states = cc.execute("SELECT COUNT(*) FROM backfill_state").fetchone()[0]
            detail_n = cc.execute("SELECT COUNT(*) FROM waybills").fetchone()[0]
        final_st = c.get("/api/admin/backfill/status").json()
        check("F6 完成后进度表只含未迁单（此处为空）",
              rest["finished"] and open_states == 0 and detail_n == 7
              and final_st["done"] == 7 and final_st["total_known"] == 7
              and final_st["pending"] == 0, str(final_st))

        # F7 存量升级：旧四态表（含 done）重建为三态，已迁单清出、未迁单可续跑
        boxes5 = os.path.join(tmp, "boxes5.db")
        with sqlite3.connect(boxes5) as cc:
            cc.executescript(
                """
                CREATE TABLE waybills (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT UNIQUE, revision INTEGER, materialized_at TEXT DEFAULT (datetime('now')));
                CREATE TABLE waybill_boxes (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    waybill_id INTEGER, box_no TEXT, position INTEGER);
                CREATE TABLE backfill_state (waybill_code TEXT PRIMARY KEY, state TEXT
                    CHECK (state IN ('pending','processing','done','failed')), error TEXT,
                    updated_at TEXT DEFAULT (datetime('now')));
                INSERT INTO waybills(code, revision) VALUES ('WB0001', 1);
                INSERT INTO waybill_boxes(waybill_id, box_no, position) VALUES (1, 'KEEP', 0);
                INSERT INTO backfill_state VALUES ('WB0001','done',NULL,datetime('now'));
                INSERT INTO backfill_state VALUES ('WB0002','pending',NULL,datetime('now'));
                INSERT INTO backfill_state VALUES ('WB0003','processing',NULL,datetime('now'));
                """
            )
            cc.commit()
        os.environ["BOXES_DB_PATH"] = boxes5
        object.__setattr__(settings, "boxes_db_path", boxes5)
        init_db()
        with sqlite3.connect(boxes5) as cc:
            schema = cc.execute(
                "SELECT sql FROM sqlite_master WHERE name='backfill_state'"
            ).fetchone()[0]
            states = dict(cc.execute(
                "SELECT waybill_code, state FROM backfill_state").fetchall())
            kept = cc.execute(
                "SELECT box_no FROM waybill_boxes WHERE waybill_id=1"
            ).fetchone()[0]
        check("F7 存量升级清已迁单、回收processing、明细不动",
              "'done'" not in schema and states == {"WB0002": "pending", "WB0003": "pending"}
              and kept == "KEEP", str(states))
        c.post("/api/admin/backfill/run?batch_size=50")
        with sqlite3.connect(boxes5) as cc:
            left = cc.execute("SELECT COUNT(*) FROM backfill_state").fetchone()[0]
            detail_n = cc.execute("SELECT COUNT(*) FROM waybills").fetchone()[0]
        check("F8 升级后未迁单按原规则续跑完成", left == 0 and detail_n == 7
              and c.get("/api/admin/backfill/status").json()["done"] == 7)

    n_fail = sum(1 for r in results if r[0] == FAIL)
    print(f"\n冒烟自测结束: {len(results) - n_fail}/{len(results)} 通过"
          + (f"，失败 {n_fail}" if n_fail else "，全部通过"))
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
