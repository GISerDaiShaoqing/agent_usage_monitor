# -*- coding: utf-8 -*-
"""资源管理修复的回归测试（纯标准库，python tests/test_resource_mgmt.py 直跑）。

覆盖任务要求的 8 组场景：连续刷新稳定性 / 数据库无变化 / 部分变化 /
WAL 模式 / 异常处理 / 并发与套餐切换 / 统计正确性与时间边界 / 历史临时
目录清理安全性。所有库为测试沙箱内构造的模拟库，绝不触碰真实用户库；
dbread 的临时空间也重定向到沙箱，结束后断言零残留。
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.readers import dbread
from app.readers import zcode_reader as zr_mod
from app.readers import opencode_reader as or_mod
from app.readers.antigravity_reader import (read_antigravity_usage,
                                            _CONV_CACHE, _CONV_CACHE_LOCK)
from app.readers.zcode_reader import read_zcode_usage
from app.readers.opencode_reader import read_opencode_usage

FAILURES: list[str] = []
NOW = datetime.now(timezone.utc)


# ---------- 模拟库构造 ----------

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(fno: int, wt: int) -> bytes:
    return _varint((fno << 3) | wt)


def _ld(fno: int, payload: bytes) -> bytes:
    return _tag(fno, 2) + _varint(len(payload)) + payload


def _vi(fno: int, val: int) -> bytes:
    return _tag(fno, 0) + _varint(val)


def _usage_blob(inp: int, out: int, cr: int, th: int) -> bytes:
    parts = []
    if inp:
        parts.append(_vi(2, inp))
    if out:
        parts.append(_vi(3, out))
    if cr:
        parts.append(_vi(5, cr))
    if th:
        parts.append(_vi(9, th))
    return b"".join(parts)


def build_conv_db(path: Path, events: list[tuple[str, int, int, int, int, int]],
                  *, wal: bool = True) -> None:
    """events: (model, epoch_sec, inp, out, cache_read, thinking)。"""
    con = sqlite3.connect(str(path))
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
    for i, (model, sec, inp, out, cr, th) in enumerate(events):
        chat = _ld(17, _ld(2, _usage_blob(inp, out, cr, th))) \
            + _ld(19, model.encode())
        gen = _ld(1, chat) + _ld(2, _varint(i))
        con.execute("INSERT INTO gen_metadata (idx, data) VALUES (?,?)",
                    (i, gen))
        step_meta = _ld(1, _vi(1, sec))
        con.execute("INSERT INTO steps (idx, metadata) VALUES (?,?)", (i, step_meta))
    con.commit()
    con.close()


def build_zcode_db(path: Path, rows: list[tuple], *, wal: bool = True) -> None:
    """rows: (provider, model, status, completed_ms, inp, out, reason, cw, cr, dur)。"""
    con = sqlite3.connect(str(path))
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE model_usage (
        provider_id TEXT, model_id TEXT, status TEXT,
        input_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER,
        cache_creation_input_tokens INTEGER, cache_read_input_tokens INTEGER,
        duration_ms INTEGER, started_at INTEGER, completed_at INTEGER)""")
    for (p, m, s, ts, inp, out, rea, cw, cr, dur) in rows:
        con.execute("INSERT INTO model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (p, m, s, inp, out, rea, cw, cr, dur, ts - 1000, ts))
    con.commit()
    con.close()


def build_opencode_db(path: Path, rows: list[tuple]) -> None:
    """1.x 主表 message：rows: (provider, model, completed_ms, inp, out, cr, cw)。"""
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE message (id INTEGER PRIMARY KEY, session_id TEXT,"
                " time_created INTEGER, time_updated INTEGER, data TEXT)")
    for i, (p, m, ts, inp, out, cr, cw) in enumerate(rows):
        data = {"role": "assistant", "providerID": p, "modelID": m,
                "tokens": {"input": inp, "output": out, "reasoning": 0,
                           "cache": {"read": cr, "write": cw}},
                "time": {"created": ts - 500, "completed": ts}}
        con.execute("INSERT INTO message VALUES (?,?,?,?,?)",
                    (i, "s1", ts - 500, ts, json.dumps(data)))
    con.commit()
    con.close()


def _temp_entries() -> int:
    """专属临时空间里的条目总数（新读取层正常运行应为 0；有界性断言用）。"""
    root = dbread.APP_TEMP_DIR
    if not root.is_dir():
        return 0
    return sum(1 for _ in root.iterdir())


def _ocgo_count() -> int:
    root = dbread.APP_TEMP_DIR.parent
    return sum(1 for d in root.glob("ocgo_*")) if root.is_dir() else 0


def t0_readers_basic(root: Path) -> None:
    """读层基础：zcode / opencode / antigravity 三个 reader 对模拟库出正解。"""
    zdb = root / "zcode" / "db.sqlite"
    zdb.parent.mkdir(parents=True, exist_ok=True)
    build_zcode_db(zdb, [
        ("opencode-go", "kimi-k2.5", "completed", int((NOW - timedelta(hours=1)).timestamp() * 1000), 1000, 200, 0, 0, 500, 12),
        ("opencode-go", "kimi-k2.5", "failed", int((NOW - timedelta(hours=2)).timestamp() * 1000), 100, 0, 0, 0, 0, 3),
    ])
    zr_mod.ZCODE_DB_CANDIDATES = (zdb,)
    rep = read_zcode_usage()
    assert rep.warnings == [], rep.warnings
    assert len(rep.rows) == 1, rep.rows
    row = rep.rows[0]
    assert row.model == "kimi-k2.5" and row.requests == 1 and row.errors == 1, row
    # input 已含 cache read：未缓存 = 1000 - 0 - 500 = 500（两次合并后取总量口径）
    assert row.cache_read == 500

    odb = root / "opencode" / "opencode.db"
    odb.parent.mkdir(parents=True, exist_ok=True)
    build_opencode_db(odb, [
        ("opencode", "gpt-5.2", int((NOW - timedelta(hours=3)).timestamp() * 1000), 800, 100, 300, 50),
    ])
    or_mod.OPENCODE_DB_CANDIDATES = (odb,)
    rep2 = read_opencode_usage()
    assert rep2.warnings == [], rep2.warnings
    assert len(rep2.rows) == 1 and rep2.rows[0].requests == 1, rep2.rows
    assert rep2.rows[0].input_uncached == 450, rep2.rows[0]

    agy = root / "agy"
    (agy / "conversations").mkdir(parents=True, exist_ok=True)
    build_conv_db(agy / "conversations" / "a.db",
                  [("gemini-4-helium", int(NOW.timestamp()) - 60, 700, 100, 3000, 50)])
    rep3 = read_antigravity_usage(agy_root=agy)
    assert len(rep3.rows) == 1 and rep3.rows[0].requests == 1, rep3.rows
    assert rep3.rows[0].processed == 700 + 100 + 3000, rep3.rows[0]
    assert rep3.rows[0].reasoning == 50
    print("  T0 readers basic PASS")


def t1_consecutive_refresh(root: Path) -> None:
    """连续 100 次刷新：结果稳定、零临时目录残留、句柄可关、缓存有界。"""
    conv = root / "conv100" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    base_sec = int(NOW.timestamp())
    for i in range(5):
        build_conv_db(conv / f"c{i}.db",
                      [(f"m{i}", base_sec - 3600 * (i + 1), 100 + i, 10, 1000, 5)])
    rep = read_antigravity_usage(agy_root=root / "conv100")
    assert rep.total_requests == 5, rep.total_requests

    tracemalloc.start()
    before_tmp = _temp_entries()
    before_ocgo = _ocgo_count()
    for i in range(100):
        r = read_antigravity_usage(agy_root=root / "conv100")
        assert r.total_requests == 5, (i, r.total_requests)
        if i % 25 == 0:
            r2 = read_antigravity_usage(
                since=NOW - timedelta(days=3), agy_root=root / "conv100")
            assert r2.total_requests == 5
    cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert _temp_entries() == before_tmp, "刷新后临时空间条目增长（泄漏）"
    assert _ocgo_count() <= before_ocgo, "出现新增 ocgo_* 残留"
    with _CONV_CACHE_LOCK:
        assert len(_CONV_CACHE) == 5, len(_CONV_CACHE)
    # 句柄零残留的硬证明：目录能整体改名 = 没有任何打开的文件句柄
    moved = root / "conv100_moved"
    (root / "conv100").rename(moved)
    moved.rename(root / "conv100")
    # 内存有界：100 次刷新的净增 < 10MB
    assert cur < 10_000_000, cur
    print("  T1 consecutive refresh PASS")


def t2_no_change(root: Path) -> None:
    """数据库无变化：不重复出副本、不产生比例级磁盘写入、缓存命中。"""
    conv = root / "conv2" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    build_conv_db(conv / "x.db",
                  [("gemini-4-neon", int(NOW.timestamp()) - 120, 500, 60, 2000, 10)])
    read_antigravity_usage(agy_root=root / "conv2")      # 预热缓存
    st0 = dbread.stats_snapshot()
    db_files = sorted((root / "conv2" / "conversations").iterdir())
    # -shm 排除：只读连接的读锁字节奏写是 SQLite 并发读的固有行为，
    # 业务数据 = 主库 + -wal
    db_files = [f for f in db_files if not f.name.endswith("-shm")]
    sig0 = [(f.name, f.stat().st_size, f.stat().st_mtime_ns) for f in db_files]
    time.sleep(0.05)
    read_antigravity_usage(agy_root=root / "conv2")
    st1 = dbread.stats_snapshot()
    sig1 = [(f.name, f.stat().st_size, f.stat().st_mtime_ns) for f in db_files]
    assert sig0 == sig1, "源库被写动了（size/mtime 变化）"
    assert st1["conv_cache_hits"] > st0["conv_cache_hits"], (st0, st1)
    assert st1["ro_opens"] == st0["ro_opens"], "无变化却重读了数据库"
    assert _temp_entries() == 0, "无变化刷新却产生了临时文件"
    print("  T2 no-change PASS")


def t3_partial_change(root: Path) -> None:
    """只动一个库：只重解析它，其余命中缓存，统计与全量重算一致。"""
    conv = root / "conv3" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    sec = int(NOW.timestamp()) - 300
    build_conv_db(conv / "a.db", [("m-a", sec, 100, 10, 500, 1)])
    build_conv_db(conv / "b.db", [("m-b", sec, 200, 20, 600, 2)])
    read_antigravity_usage(agy_root=root / "conv3")
    st0 = dbread.stats_snapshot()
    # 只给 b.db 追加一条新事件（经真实写入方路径）
    con = sqlite3.connect(str(conv / "b.db"), isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("BEGIN")
    i = 1
    chat = _ld(17, _ld(2, _usage_blob(70, 7, 70, 7))) + _ld(19, b"m-b")
    con.execute("INSERT INTO gen_metadata (idx, data) VALUES (?,?)",
                (i, _ld(1, chat) + _ld(2, _varint(i))))
    con.execute("INSERT INTO steps (idx, metadata) VALUES (?,?)",
                (i, _ld(1, _vi(1, sec + 1))))
    con.execute("COMMIT")
    con.close()
    rep = read_antigravity_usage(agy_root=root / "conv3")
    st1 = dbread.stats_snapshot()
    assert st1["conv_parses"] == st0["conv_parses"] + 1, \
        (st0["conv_parses"], st1["conv_parses"])   # 只重解析了变动的那个库
    totals = {r.model: r.requests for r in rep.rows}
    assert totals == {"m-a": 1, "m-b": 2}, totals
    # 与全量重算一致
    with _CONV_CACHE_LOCK:
        _CONV_CACHE.clear()
    rep_full = read_antigravity_usage(agy_root=root / "conv3")
    assert {r.model: r.requests for r in rep_full.rows} == totals
    print("  T3 partial change PASS")


def t4_wal_mode(root: Path) -> None:
    """WAL：读已提交、不读未提交、checkpoint 后照常、不明显阻塞写入方。"""
    conv = root / "conv4" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    sec = int(NOW.timestamp()) - 60
    db = conv / "w.db"
    build_conv_db(db, [("wm", sec, 10, 1, 10, 1)])
    writer = sqlite3.connect(str(db), isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    rep0 = read_antigravity_usage(agy_root=root / "conv4")
    assert rep0.rows[0].requests == 1, rep0.rows
    # 未提交事务：读者不可见
    writer.execute("BEGIN")
    chat = _ld(17, _ld(2, _usage_blob(99, 9, 99, 9))) + _ld(19, b"wm")
    writer.execute("INSERT INTO gen_metadata (idx, data) VALUES (?,?)",
                   (1, _ld(1, chat) + _ld(2, _varint(1))))
    writer.execute("INSERT INTO steps (idx, metadata) VALUES (?,?)",
                   (1, _ld(1, _vi(1, sec + 5))))
    rep_mid = read_antigravity_usage(agy_root=root / "conv4")
    assert rep_mid.rows[0].requests == 1, ("读到了未提交事务", rep_mid.rows)
    writer.execute("COMMIT")
    rep1 = read_antigravity_usage(agy_root=root / "conv4")
    assert rep1.rows[0].requests == 2, ("漏了仅存在于 WAL 的新数据", rep1.rows)
    # checkpoint（wal 截断）后照常正确
    t0 = time.perf_counter()
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    rep2 = read_antigravity_usage(agy_root=root / "conv4")
    dt = time.perf_counter() - t0
    assert rep2.rows[0].requests == 2, rep2.rows
    assert dt < 5.0, dt
    writer.close()
    print("  T4 WAL mode PASS")


def t5_exceptions(root: Path) -> None:
    """锁死/损坏/缺失/永久性 SQL 错误：零落盘、不崩溃、可恢复、沿用上次。

    读取层已无文件复制兜底：锁死 → 有限重试后 DBReadError（不建任何
    文件）；损坏/缺表 → DBSchemaError 立即上报；有缓存的库沿用上次结果。
    """
    base = root / "exc"
    base.mkdir(parents=True, exist_ok=True)
    dbread.reset_stats()
    # a) 锁死（DELETE 模式 + BEGIN EXCLUSIVE）：ro 读不动 → 重试耗尽抛
    #    DBReadError；全程不建任何临时文件
    ldb = base / "locked.db"
    con = sqlite3.connect(str(ldb))
    con.execute("CREATE TABLE t (v INTEGER)")
    con.execute("INSERT INTO t VALUES (42)")
    con.commit()
    con.close()
    w = sqlite3.connect(str(ldb), isolation_level=None)
    w.execute("PRAGMA journal_mode=DELETE")
    w.execute("BEGIN EXCLUSIVE")
    t0 = time.perf_counter()
    try:
        dbread.read_live_db(ldb, lambda c: c.execute(
            "SELECT v FROM t").fetchone(), busy_ms=60, attempts=2)
        raise AssertionError("锁死时应当抛 DBReadError")
    except dbread.DBReadError:
        pass
    dt = time.perf_counter() - t0
    assert dt < 3.0, f"锁死重试耗时过长：{dt:.2f}s"
    st = dbread.stats_snapshot()
    assert st["read_failures"] == 1, st
    assert _temp_entries() == 0, "锁死路径产生了临时文件"
    w.execute("ROLLBACK")
    w.close()
    # 解锁后立刻恢复
    row = dbread.read_live_db(ldb, lambda c: c.execute(
        "SELECT v FROM t").fetchone())
    assert row[0] == 42, row

    # b) 损坏库：DBSchemaError 立即上报（不重试）；reader 层告警跳过
    (base / "bad.db").write_bytes(b"not a sqlite database at all" * 10)
    dbread.reset_stats()
    try:
        dbread.read_live_db(base / "bad.db", lambda c: c.execute(
            "SELECT 1 FROM sqlite_master").fetchone())
        raise AssertionError("损坏库应当抛 DBSchemaError")
    except dbread.DBSchemaError:
        pass
    st = dbread.stats_snapshot()
    assert st["ro_opens"] == 1 and st["ro_retries"] == 0, st   # 永久性错误不重试
    assert st["schema_errors"] == 1

    # c) reader 层：坏库跳过、好库照常、不残留
    agy = base / "agy"
    conv = agy / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    sec = int(NOW.timestamp()) - 30
    build_conv_db(conv / "good.db", [("gm", sec, 10, 1, 5, 0)])
    (conv / "bad.db").write_bytes(b"not a sqlite database at all" * 10)
    rep = read_antigravity_usage(agy_root=agy)
    assert any("暂时不可读" in x for x in rep.warnings), rep.warnings
    assert len(rep.rows) == 1 and rep.rows[0].model == "gm", rep.rows
    assert _temp_entries() == 0

    # d) 文件消失：状态不可读 + 无历史缓存 → 跳过
    from app.readers.antigravity_reader import _load_conversation
    entry, extra = _load_conversation(conv / "no_such.db")
    assert entry is None and extra, (entry, extra)

    # e) 读失败沿用上次成功结果（不显示成归零）：先成功读入缓存，再把
    #    库锁死，刷新应仍给出上次的统计并带"沿用上次结果"告警
    rep_before = read_antigravity_usage(agy_root=agy)
    with _CONV_CACHE_LOCK:
        good_key = _CONV_CACHE[conv / "good.db"].key
    w2 = sqlite3.connect(str(conv / "good.db"), isolation_level=None)
    w2.execute("PRAGMA journal_mode=DELETE")   # 切 DELETE 让 ro 读能被锁住
    w2.execute("BEGIN EXCLUSIVE")
    try:
        rep_locked = read_antigravity_usage(agy_root=agy)
    finally:
        w2.execute("ROLLBACK")
        w2.close()
    # 切 journal_mode 本身改了文件 → 键变化触发重读 → 锁死 → 沿用上次
    assert rep_locked.total_requests == rep_before.total_requests == 1,         (rep_before.total_requests, rep_locked.total_requests)
    assert any("沿用上次结果" in x for x in rep_locked.warnings),         rep_locked.warnings
    assert _temp_entries() == 0
    print("  T5 exceptions PASS")


def t6_concurrency_and_switch(root: Path) -> None:
    """并发读 + 小部件互斥/套餐切换丢弃过期结果。"""
    conv = root / "conv6" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    sec = int(NOW.timestamp()) - 90
    build_conv_db(conv / "c.db", [("cm", sec, 10, 1, 10, 1)])
    errs: list[str] = []
    before_tmp = _temp_entries()

    def _rd():
        try:
            r = read_antigravity_usage(agy_root=root / "conv6")
            assert r.total_requests == 1
        except Exception as exc:            # noqa: BLE001
            errs.append(repr(exc))
    threads = [threading.Thread(target=_rd) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs, errs
    assert _temp_entries() == before_tmp, "并发读产生了临时文件"

    from app.widget import QuotaWidget
    w = QuotaWidget.__new__(QuotaWidget)
    w._q = queue.Queue()
    w.plan = SimpleNamespace(id="antigravity")
    w._q.put(("opencode-go", "old-snap", None, None))
    w._q.put(("antigravity", "new-snap", None, None))
    item = w._drain_queue()
    assert item is not None and item[0] == "antigravity", item
    w._q.put(("opencode-go", "old-snap", None, None))
    assert w._drain_queue() is None, "只剩过期套餐结果时应返回 None"

    w2 = QuotaWidget.__new__(QuotaWidget)
    w2._fetch_lock = threading.Lock()
    w2._fetch_lock.acquire()
    try:
        assert w2._fetch_locked() is None, "占用中应返回 None（不堆积）"
    finally:
        w2._fetch_lock.release()
    print("  T6 concurrency & switch PASS")


def t7_stats_and_time_boundaries(root: Path) -> None:
    """时间边界：cutoff 精确、跨日/滚动窗口正确、库删除/新增不重复不漏计。"""
    conv = root / "conv7" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    sec_now = int(NOW.timestamp())
    build_conv_db(conv / "a.db", [
        ("mm", sec_now - 3600, 10, 1, 20, 0),          # 1 小时前
        ("mm", sec_now - 3 * 86400, 20, 2, 40, 0),     # 3 天前
        ("mm", sec_now - 10 * 86400, 30, 3, 60, 0),    # 10 天前
    ])
    since_7d = NOW - timedelta(days=7)
    rep7 = read_antigravity_usage(since=since_7d, agy_root=root / "conv7")
    assert rep7.total_requests == 2, rep7.total_requests     # 1h + 3d
    assert rep7.rows[0].processed == (10 + 1 + 20) + (20 + 2 + 40), rep7.rows
    rep_all = read_antigravity_usage(agy_root=root / "conv7")
    assert rep_all.total_requests == 3, rep_all.total_requests
    # 跨日重算一致：清缓存前后同 since 结果完全一致
    with _CONV_CACHE_LOCK:
        _CONV_CACHE.clear()
    rep7_again = read_antigravity_usage(since=since_7d, agy_root=root / "conv7")
    assert [r.processed for r in rep7.rows] == [r.processed for r in rep7_again.rows]
    assert [r.requests for r in rep7.rows] == [r.requests for r in rep7_again.rows]
    # 库删除：缓存同步清退，统计立刻回落（不重复计数）
    (conv / "a.db").unlink()
    for extra in ("a.db-wal", "a.db-shm"):
        p = conv / extra
        if p.exists():
            p.unlink()
    rep_del = read_antigravity_usage(agy_root=root / "conv7")
    assert rep_del.total_requests == 0, rep_del.total_requests
    with _CONV_CACHE_LOCK:
        assert len(_CONV_CACHE) == 0, len(_CONV_CACHE)
    # 新增库：立刻计入
    build_conv_db(conv / "b.db", [("nn", sec_now - 30, 5, 1, 5, 1)])
    rep_new = read_antigravity_usage(agy_root=root / "conv7")
    assert rep_new.total_requests == 1 and rep_new.rows[0].model == "nn"
    print("  T7 stats & boundaries PASS")


def t8_cleanup_safety(root: Path) -> None:
    """历史 ocgo_* 清理：只处理确属旧版 DaiPulse 且空闲的目标。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import cleanup_ocgo_temp as cut

    sandbox = root / "clean_sandbox"
    def mk(name: str) -> Path:
        d = sandbox / name
        d.mkdir(parents=True, exist_ok=True)
        return d
    # 可清理：合法旧副本（db + wal + shm，SQLite 头）
    e1 = mk("ocgo_aaaa1111")
    _make_sqlite(e1, "db.sqlite")
    for sfx in ("-wal", "-shm"):
        (e1 / ("db.sqlite" + sfx)).write_bytes(b"x" * 16)
    e2 = mk("ocgo_oc_bbbb2222")
    _make_sqlite(e2, "opencode.db")
    # 不可清理：未知文件 / 非 SQLite / 子目录 / 被占用 / 联接
    (mk("ocgo_cccc3333") / "notes.txt").write_text("hi")
    (mk("ocgo_dddd4444") / "weird.db").write_bytes(b"garbage")
    (mk("ocgo_eeee5555") / "sub").mkdir()
    mk("ocgo_ffff6666") / "busy.db"
    (mk("ocgo_ffff6666") / "busy.db").write_bytes(
        b"SQLite format 3\x00" + b"\x00" * 2048)
    busy_fd = os.open(str(mk("ocgo_ffff6666") / "busy.db"), os.O_RDWR | os.O_BINARY)
    import msvcrt
    os.lseek(busy_fd, 0x40000000, os.SEEK_SET)
    msvcrt.locking(busy_fd, msvcrt.LK_NBLCK, 1)     # 模拟持有锁 → busy
    # 目录联接（指向外部）→ 拒绝（junction 目标路径不能预创建为真目录）
    junction = sandbox / "ocgo_gggg7777"
    target = root / "junction_target"
    target.mkdir(exist_ok=True)
    r = subprocess_run(["cmd", "/c", "mklink", "/J",
                        str(junction), str(target)])
    assert r == 0, "mklink /J 不可用"
    # 外来同前缀
    (mk("otherapp_zzzzzz") / "data.db").write_bytes(b"x")
    # dry-run 分类
    res = {}
    for d in sorted(sandbox.iterdir()):
        if cut.LEGACY_NAME_RE.match(d.name):
            res[d.name] = cut.classify(d, sandbox)
    assert res["ocgo_aaaa1111"].category == "eligible", res["ocgo_aaaa1111"]
    assert res["ocgo_oc_bbbb2222"].category == "eligible", res["ocgo_oc_bbbb2222"]
    assert res["ocgo_cccc3333"].category == "unknown", res["ocgo_cccc3333"]
    assert res["ocgo_dddd4444"].category == "unknown", res["ocgo_dddd4444"]
    assert res["ocgo_eeee5555"].category == "unknown", res["ocgo_eeee5555"]
    assert res["ocgo_ffff6666"].category == "busy", res["ocgo_ffff6666"]
    assert res["ocgo_gggg7777"].category == "reparse", res["ocgo_gggg7777"]
    assert "otherapp_zzzzzz" not in res, sorted(res)
    # --apply：只删 eligible，其他原样
    cut.main_apply_items([res["ocgo_aaaa1111"], res["ocgo_oc_bbbb2222"]], sandbox)
    assert not (sandbox / "ocgo_aaaa1111").exists()
    assert not (sandbox / "ocgo_oc_bbbb2222").exists()
    for keep in ("ocgo_cccc3333", "ocgo_dddd4444", "ocgo_eeee5555",
                 "ocgo_ffff6666", "ocgo_gggg7777", "otherapp_zzzzzz"):
        assert (sandbox / keep).exists(), keep
    msvcrt.locking(busy_fd, msvcrt.LK_UNLCK, 1)
    os.close(busy_fd)
    print("  T8 cleanup safety PASS")


# ===================== 二次审计新增回归（T9–T14） =====================

def t9_failure_plus_cleanup_failure_bounded(root: Path) -> None:
    """持续读取失败 + 模拟"清理失败"同时发生，连刷 10 轮磁盘占用有界。

    新读取层没有任何文件复制路径：即便把删除原语全部打成失败，
    读取层也不会产生一个临时文件；锁死的库沿用上次结果并告警。
    每轮 = 5 个库全部锁死 → 15 次库级读取失败（3 次尝试 × 5 库），
    10 轮共 150 次；锁死期间文件不变、失败不更新缓存键 → 每轮都会
    重新尝试读取（数据可读时立即恢复，见末尾断言）。
    """
    conv = root / "conv9" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    sec = int(NOW.timestamp()) - 60
    for i in range(5):
        build_conv_db(conv / f"c{i}.db", [(f"m{i}", sec, 10, 1, 10, 1)])
    read_antigravity_usage(agy_root=root / "conv9")     # 预热缓存
    writers = []
    for i in range(5):
        w = sqlite3.connect(str(conv / f"c{i}.db"), isolation_level=None)
        w.execute("PRAGMA journal_mode=DELETE")
        w.execute("BEGIN EXCLUSIVE")
        writers.append(w)
    import shutil as _shutil
    orig_rmtree, orig_unlink, orig_remove = _shutil.rmtree, os.unlink, os.remove

    def _deny(*a, **k):
        raise PermissionError("sandbox: deletion blocked")

    _shutil.rmtree, os.unlink, os.remove = _deny, _deny, _deny
    # 每轮 = 5 库 × 3 次尝试；锁死路径单库约 1.5s，10 轮足以证明"占用
    # 不随刷新次数增长"（每轮后临时空间都必须为 0）
    try:
        for i in range(10):
            r = read_antigravity_usage(agy_root=root / "conv9")
            assert r.total_requests == 5, (i, r.total_requests)   # 沿用上次
            assert any("沿用上次结果" in x for x in r.warnings), (i, r.warnings[:1])
            assert _temp_entries() == 0, f"第 {i} 轮刷新产生了临时文件"
    finally:
        _shutil.rmtree, os.unlink, os.remove = orig_rmtree, orig_unlink, orig_remove
        for w in writers:
            w.execute("ROLLBACK")
            w.close()
    assert _temp_entries() == 0, "失败刷新期间产生了临时文件"
    src_files = sorted(p.name for p in conv.iterdir())
    extra = [f for f in src_files if not f.endswith((".db", "-wal", "-shm"))]
    assert not extra, extra
    r = read_antigravity_usage(agy_root=root / "conv9")
    assert r.total_requests == 5 and not any("沿用" in x for x in r.warnings), \
        (r.total_requests, r.warnings)
    print("  T9 failure+cleanup-failure bounded PASS")


def t10_delete_journal_uncommitted_and_rollback(root: Path) -> None:
    """DELETE journal 模式：未提交事务与 ROLLBACK 不得读到任何中间结果。

    独立复核曾用此场景复现裸拷贝快照读到 SUM=126（真值 0）的 bug。
    """
    db = root / "dj.db"
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA journal_mode=DELETE")
    con.execute("PRAGMA cache_size=2")          # 小缓存：促使脏页写回主库
    con.execute("CREATE TABLE t (v INTEGER DEFAULT 0)")
    con.executemany("INSERT INTO t (v) VALUES (0)", [()] * 128)
    con.commit()
    con.close()
    assert dbread.read_live_db(db, lambda c: c.execute(
        "SELECT SUM(v) FROM t").fetchone())[0] == 0

    w = sqlite3.connect(str(db), isolation_level=None)
    w.execute("PRAGMA cache_size=2")
    w.execute("BEGIN EXCLUSIVE")
    w.execute("UPDATE t SET v=1")               # 128 行脏页，未提交
    # EXCLUSIVE 锁下 ro 读被 SQLite 拒绝（正确行为）→ DBReadError，
    # 绝不会绕过锁去读到中间页
    try:
        val = dbread.read_live_db(db, lambda c: c.execute(
            "SELECT SUM(v) FROM t").fetchone(), busy_ms=50, attempts=2)
        raise AssertionError(f"EXCLUSIVE 锁下不应读到任何值，却读到 {val}")
    except dbread.DBReadError:
        pass
    w.execute("ROLLBACK")                       # 最终真值仍是 0
    w.close()
    assert dbread.read_live_db(db, lambda c: c.execute(
        "SELECT SUM(v) FROM t").fetchone())[0] == 0
    assert _temp_entries() == 0
    print("  T10 DELETE journal uncommitted/rollback PASS")


def t11_wal_active_write_and_checkpoint(root: Path) -> None:
    """WAL 活跃写入 + 并发 checkpoint：只读到一致的已提交数据。"""
    conv = root / "conv11" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    sec = int(NOW.timestamp()) - 60
    db = conv / "w.db"
    build_conv_db(db, [("wm", sec, 1, 1, 1, 0)])
    read_antigravity_usage(agy_root=root / "conv11")
    writer = sqlite3.connect(str(db), isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    stop = threading.Event()
    seen: list[int] = []
    errs: list[str] = []

    def _reader_loop():
        while not stop.is_set():
            try:
                rep = read_antigravity_usage(agy_root=root / "conv11")
                seen.append(rep.total_requests)
            except Exception as exc:               # noqa: BLE001
                errs.append(repr(exc))
            time.sleep(0.002)

    rd = threading.Thread(target=_reader_loop)
    rd.start()
    try:
        for i in range(1, 41):                   # 写 → 提交 → 周期性 checkpoint
            writer.execute("BEGIN")
            chat = _ld(17, _ld(2, _usage_blob(1, 1, 1, 0))) + _ld(19, b"wm")
            writer.execute("INSERT INTO gen_metadata (idx, data) VALUES (?,?)",
                           (i, _ld(1, chat) + _ld(2, _varint(i))))
            writer.execute("INSERT INTO steps (idx, metadata) VALUES (?,?)",
                           (i, _ld(1, _vi(1, sec + i))))
            writer.execute("COMMIT")
            if i % 7 == 0:
                writer.execute("PRAGMA wal_checkpoint(PASSIVE)")
            if i % 13 == 0:
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            time.sleep(0.003)
    finally:
        stop.set()
        rd.join()
        writer.close()
    assert not errs, errs
    # 读到的请求数必须单调不减（每轮读到的都是某个已提交状态，不会回退）
    assert seen == sorted(seen), f"读到了回退的状态序列 {seen[:20]}"
    assert seen[-1] == 41, seen[-1]              # 1 条初始 + 40 条新提交
    assert all(1 <= v <= 41 for v in seen)
    assert _temp_entries() == 0
    print(f"  T11 WAL active write + checkpoint PASS（{len(seen)} 次并发读）")


def t12_foreign_file_dir_not_deleted(root: Path) -> None:
    """符合快照命名规则但含陌生文件的目录，不得被自动删除。

    新读取层已没有快照目录，也没有任何自动删除逻辑——本测试钉死这个
    属性：在专属临时空间里放一个"看起来像遗留快照"的目录，做任意次
    读取后它必须原样存在；并断言 sweep 接口不存在（防止未来被重新
    引入时悄悄绕过本测试）。
    """
    dbread.APP_TEMP_DIR.mkdir(parents=True, exist_ok=True)
    decoy = dbread.APP_TEMP_DIR / "snap-99999999-01234567"
    decoy.mkdir(exist_ok=True)
    (decoy / "notes.txt").write_text("user data", encoding="utf-8")
    (decoy / "x.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
    assert not hasattr(dbread, "sweep_stale_snapshots")
    assert not hasattr(dbread, "startup_sweep")
    db = root / "t12.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE t (v)")
    con.commit()
    con.close()
    for _ in range(20):
        dbread.read_live_db(db, lambda c: c.execute(
            "SELECT COUNT(*) FROM t").fetchone())
    assert decoy.exists()
    assert (decoy / "notes.txt").read_text(encoding="utf-8") == "user data"
    print("  T12 foreign-file dir untouched PASS")


def _run_tool_apply(cut, sandbox: Path) -> int:
    import contextlib
    import io
    argv = sys.argv
    sys.argv = ["cleanup_ocgo_temp.py", "--apply", "--temp-dir", str(sandbox)]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = cut.main()
    finally:
        sys.argv = argv
    return rc


def t13_unknown_process_state_no_delete(root: Path) -> None:
    """进程存活状态无法确认时，不得自动删除关联目录。

    读取层已无基于 pid 的自动删除；这里验证清理工具的 --apply 保险：
    进程查询失败/状态未知 → 拒绝执行删除；确认无进程 → 正常删除。
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import cleanup_ocgo_temp as cut
    sandbox = root / "clean13"
    d = sandbox / "ocgo_abcd1234"
    d.mkdir(parents=True)
    _make_sqlite(d, "db.sqlite")
    items, err = cut.scan(sandbox)
    assert err is None and items and items[0].category == "eligible", (err, items)

    def _query_failed():
        raise OSError("process query failed")

    orig = cut.python_processes_running
    try:
        cut.python_processes_running = lambda: None          # 查询失败 → None
        rc = _run_tool_apply(cut, sandbox)
        assert rc == 2 and d.exists(), (rc, "None 时不应删除")
        cut.python_processes_running = _query_failed         # 抛异常 → 状态未知
        rc = _run_tool_apply(cut, sandbox)
        assert rc == 2 and d.exists(), (rc, "查询异常时不应删除")
        cut.python_processes_running = lambda: []             # 确认无进程
        rc = _run_tool_apply(cut, sandbox)
        assert rc == 0 and not d.exists(), (rc, "确认无进程后应删除")
    finally:
        cut.python_processes_running = orig
    print("  T13 unknown process state no-delete PASS")


def t14_permanent_sql_error_no_copy(root: Path) -> None:
    """缺表 / 字段错误等永久性 SQL 错误：不得重试、不得触发任何复制。"""
    dbread.reset_stats()
    db = root / "perm.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE t (v INTEGER)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    files_before = sorted(p.name for p in root.iterdir())
    tmp_before = _temp_entries()
    cases = [
        ("缺表", "SELECT * FROM nosuch_table"),
        ("缺字段", "SELECT nosuch_col FROM t"),
        ("语法错", "SELEC v FROM t"),
    ]
    for label, sql in cases:
        try:
            dbread.read_live_db(
                db, lambda c, _sql=sql: c.execute(_sql).fetchall(),
                busy_ms=50, attempts=3)
            raise AssertionError(f"{label} 应当抛 DBSchemaError")
        except dbread.DBSchemaError:
            pass
    dbread.reset_stats()
    for _ in range(100):
        try:
            dbread.read_live_db(db, lambda c: c.execute(
                "SELECT * FROM nosuch_table").fetchall())
        except dbread.DBSchemaError:
            pass
    st = dbread.stats_snapshot()
    assert st["ro_opens"] == 100 and st["ro_retries"] == 0, st
    assert st["schema_errors"] == 100 and st["read_failures"] == 0, st
    assert _temp_entries() == tmp_before, "永久性错误路径产生了临时文件"
    files_after = sorted(p.name for p in root.iterdir())
    assert files_after == files_before, (files_before, files_after)
    print("  T14 permanent SQL error no-copy PASS")


def t15_steps_schema_failures_keep_cache(root: Path) -> None:
    """steps 表缺失/字段缺失/读取异常：SQL 错误传播、沿用上次有效缓存
    （绝不用空结果或不完整结果覆盖缓存）；恢复后正常重读；单条 blob
    损坏仍按行丢弃计数（与整个 SQL 查询失败区分）。"""
    conv = root / "conv15" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    sec = int(NOW.timestamp()) - 60
    build_conv_db(conv / "a.db", [("ma", sec, 10, 1, 10, 0)])
    build_conv_db(conv / "b.db", [("mb", sec, 20, 2, 20, 0)])
    rep = read_antigravity_usage(agy_root=root / "conv15")
    assert rep.total_requests == 2, rep.total_requests

    # a) 删掉 b.db 的 steps 表 → SQL 失败传播（缺表=永久性错误）→
    #    该库沿用上次结果，统计不掉库
    con = sqlite3.connect(str(conv / "b.db"))
    con.execute("DROP TABLE steps")
    con.commit()
    con.close()
    dbread.reset_stats()
    rep2 = read_antigravity_usage(agy_root=root / "conv15")
    assert rep2.total_requests == 2, rep2.total_requests
    assert any("沿用上次结果" in x for x in rep2.warnings), rep2.warnings
    st = dbread.stats_snapshot()
    assert st["schema_errors"] >= 1, st            # 缺表被分类为永久性错误
    assert st["read_failures"] == 0, st            # 不走重试耗尽路径

    # b) steps 重建但缺 metadata 字段 → 同样传播 + 沿用
    con = sqlite3.connect(str(conv / "b.db"))
    con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, other BLOB)")
    con.commit()
    con.close()
    rep3 = read_antigravity_usage(agy_root=root / "conv15")
    assert rep3.total_requests == 2, rep3.total_requests
    assert any("沿用上次结果" in x for x in rep3.warnings), rep3.warnings

    # c) 恢复：重建正确 schema（含数据）→ 正常重读、告警消失；
    #    期间 b 库的旧缓存从未被空/不完整结果覆盖
    con = sqlite3.connect(str(conv / "b.db"))
    con.execute("DROP TABLE steps")
    con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
    con.execute("INSERT INTO steps (idx, metadata) VALUES (?,?)",
                (0, _ld(1, _vi(1, sec))))
    con.commit()
    con.close()
    rep4 = read_antigravity_usage(agy_root=root / "conv15")
    assert rep4.total_requests == 2, rep4.total_requests
    assert not any("沿用上次结果" in x for x in rep4.warnings), rep4.warnings
    assert {r.model: r.requests for r in rep4.rows} == {"ma": 1, "mb": 1}

    # d) 单条 blob 损坏 ≠ SQL 失败：好行照常计入，坏行按行计数丢弃
    con = sqlite3.connect(str(conv / "b.db"))
    con.execute("INSERT INTO gen_metadata (idx, data) VALUES (?,?)",
                (9, b"\xff\xff\xff"))
    con.commit()
    con.close()
    rep5 = read_antigravity_usage(agy_root=root / "conv15")
    assert rep5.total_requests == 2, rep5.total_requests
    assert any("1 行损坏" in x for x in rep5.warnings), rep5.warnings
    print("  T15 steps schema failures keep cache PASS")


def _make_sqlite(dir_: Path, name: str) -> Path:
    p = dir_ / name
    con = sqlite3.connect(str(p))
    con.execute("CREATE TABLE t (v INTEGER)")
    con.commit()
    con.close()
    return p


def subprocess_run(cmd: list[str]) -> int:
    import subprocess
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return 0 if r.returncode == 0 else 1


# ---------- runner ----------

TESTS = [t0_readers_basic, t1_consecutive_refresh, t2_no_change,
         t3_partial_change, t4_wal_mode, t5_exceptions,
         t6_concurrency_and_switch, t7_stats_and_time_boundaries,
         t8_cleanup_safety, t9_failure_plus_cleanup_failure_bounded,
         t10_delete_journal_uncommitted_and_rollback,
         t11_wal_active_write_and_checkpoint, t12_foreign_file_dir_not_deleted,
         t13_unknown_process_state_no_delete, t14_permanent_sql_error_no_copy,
         t15_steps_schema_failures_keep_cache]


def main() -> int:
    sandbox = Path(tempfile.mkdtemp(prefix="dp_res_test_"))
    # dbread 临时空间重定向到沙箱（不动真实 %TEMP%）；锁等待调短——
    # 测试里锁死路径只需验证"有界 + 沿用上次结果"，不必等满生产超时
    dbread.APP_TEMP_DIR = sandbox / "DaiPulse"
    dbread.DEFAULT_BUSY_MS = 40
    dbread.RETRY_BUSY_MS = 20
    ok = True
    for fn in TESTS:
        root = sandbox / fn.__name__
        root.mkdir(parents=True, exist_ok=True)
        t0 = time.perf_counter()
        try:
            fn(root)
            print(f"PASS {fn.__name__} ({time.perf_counter() - t0:.1f}s)")
        except Exception as exc:                     # noqa: BLE001
            ok = False
            import traceback
            print(f"FAIL {fn.__name__}: {exc!r}")
            traceback.print_exc()
            FAILURES.append(fn.__name__)
    # 收尾断言：全程零 ocgo_* 新残留（沙箱内）、快照目录归零
    leftovers = ([d.name for d in dbread.APP_TEMP_DIR.iterdir()
                  if d.name.startswith("snap-")]
                 if dbread.APP_TEMP_DIR.is_dir() else [])
    # T12 故意放置的诱饵目录是预期存在的，不算残留
    leftovers = [n for n in leftovers if n != "snap-99999999-01234567"]
    print(f"沙箱快照残留：{leftovers or '无'}")
    if leftovers:
        ok = False
    shutil.rmtree(sandbox, ignore_errors=True)
    print("=" * 50)
    print("ALL PASS" if ok else f"FAILED: {FAILURES}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
