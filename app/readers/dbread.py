"""统一 SQLite 只读读取层：mode=ro 直读 + 有限重试，零文件复制。

历史教训（两次）：
  1. 旧实现每次读取都把源库（含 WAL）整份拷到 %TEMP%\\ocgo_* 且从不删除
     ——Antigravity 会话库轮询下每分钟在 C 盘堆出 ~95MB，两天耗掉 64GB；
  2. 修复版的"校验快照兜底"仍然靠裸文件复制：DELETE journal 模式下会读到
     未提交事务的中间页（独立复核实测：UPDATE 未提交时快照 SUM 读到
     126/128，源库 ROLLBACK 后真值为 0，而 quick_check 照样通过），且
     删除失败时快照目录随刷新次数无界增长。

所以本模块**不再做任何文件复制**：
  - 只用 URI 只读连接（mode=ro + query_only + busy_timeout）。WAL 库的
    并发读是 SQLite 的本职：读 -shm 锁字节、读 -wal 里已提交的事务，
    由 SQLite 自己保证读到的是一致的已提交状态；
  - 瞬时错误（BUSY / LOCKED）有限次数、短退避重试；
  - 永久性错误（缺表、缺字段、SQL 语法错、库损坏）不重试直接外抛——
    重试和复制都救不了 schema 问题，调用方按各自口径告警；
  - 重试耗尽抛 DBReadError——调用方沿用上次成功结果并标记暂未更新，
    绝不把读取失败显示成"用量归零"，也绝不在磁盘上留任何东西。

不使用 immutable=1（源库在活跃写入会读到过期数据）；不执行
VACUUM / checkpoint；不修改源库 journal_mode；绝不写业务数据。

DEBUG 观测：环境变量 DAIPULSE_DEBUG=1 时把事件写到
%TEMP%\\DaiPulse\\dbread.log（超 1MB 截断重写；这是本模块唯一的落盘
行为，且仅在显式开启调试时发生）；正常模式零输出。STATS 计数器常驻
内存（ro_opens / ro_retries / read_failures / conv_cache_hits 等）。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Callable, TypeVar
from urllib.parse import quote

T = TypeVar("T")


class DBReadError(RuntimeError):
    """只读读取在有限重试后仍失败（调用方沿用上次结果 / 告警）。"""


class DBSchemaError(DBReadError):
    """永久性错误：缺表 / 缺字段 / SQL 语法错 / 库损坏——重试无意义。"""


APP_TEMP_DIR = Path(tempfile.gettempdir()) / "DaiPulse"   # 仅调试日志用

# 单次尝试的锁等待上限。第一次尝试等满它（写入方的短事务通常几十毫秒
# 内提交，正常并发读零重试）；后续重试只做短超时快探。测试可调小。
DEFAULT_BUSY_MS = 800
# 后续重试的短超时（撞上长锁就不再等满 DEFAULT_BUSY_MS）
RETRY_BUSY_MS = 80

# 进程内计数器（测试/排查断言用）
STATS: dict[str, int] = {
    "ro_opens": 0,
    "ro_retries": 0,
    "read_failures": 0,
    "schema_errors": 0,
    "conv_cache_hits": 0,
    "conv_parses": 0,
}
_stats_lock = threading.Lock()


def bump(key: str, n: int = 1) -> None:
    with _stats_lock:
        STATS[key] = STATS.get(key, 0) + n


def stats_snapshot() -> dict[str, int]:
    with _stats_lock:
        return dict(STATS)


def reset_stats() -> None:
    with _stats_lock:
        for k in STATS:
            STATS[k] = 0


def _log_debug(msg: str) -> None:
    if os.environ.get("DAIPULSE_DEBUG") != "1":
        return
    line = f"{datetime.now().strftime('%m-%d %H:%M:%S')} {msg}\n"
    try:
        APP_TEMP_DIR.mkdir(parents=True, exist_ok=True)
        log = APP_TEMP_DIR / "dbread.log"
        if log.exists() and log.stat().st_size + len(line) > 1_000_000:
            log.write_text(line, encoding="utf-8")     # 截断重写，保最新
        else:
            with open(log, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError:
        pass


# ---- 错误分类 ----

# SQLite 扩展错误码（sqlite3.connect 后由 Python 暴露在异常上）
_BUSY_CODES = {
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
    getattr(sqlite3, "SQLITE_BUSY_RECOVERY", 0),
    getattr(sqlite3, "SQLITE_BUSY_SNAPSHOT", 0),
    getattr(sqlite3, "SQLITE_BUSY_TIMEOUT", 0),
}
# 永久性错误：schema / 语法 / 损坏 / 不是数据库——重试与复制都无意义
_PERM_CODES = {
    sqlite3.SQLITE_ERROR, sqlite3.SQLITE_INTERNAL, sqlite3.SQLITE_PERM,
    sqlite3.SQLITE_ABORT, sqlite3.SQLITE_MISUSE,
    sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTFOUND, sqlite3.SQLITE_SCHEMA,
    getattr(sqlite3, "SQLITE_CORRUPT_VTAB", 0),
    getattr(sqlite3, "SQLITE_NOTADB", 0),
}


def _classify(exc: BaseException) -> str:
    """'permanent' | 'transient' | 'non_sqlite'。"""
    if isinstance(exc, sqlite3.ProgrammingError):
        # OperationalError 才承载 BUSY/LOCKED；ProgrammingError 多为误用。
        # 但"no such table"/"no such column"在某些版本是 OperationalError，
        # 由下方错误码与消息兜底识别
        return "permanent"
    if not isinstance(exc, sqlite3.Error):
        return "non_sqlite"
    code = getattr(exc, "sqlite_errorcode", None)
    if code in _BUSY_CODES:
        return "transient"
    if code in _PERM_CODES:
        return "permanent"
    msg = str(exc).lower()
    if "database is locked" in msg or "database table is locked" in msg \
            or "database schema is locked" in msg:
        return "transient"
    # "unable to open database file" 可能是瞬时占用（Windows 共享冲突）
    if "unable to open database file" in msg:
        return "transient"
    if "no such table" in msg or "no such column" in msg \
            or "no such function" in msg or "syntax error" in msg \
            or "file is not a database" in msg or "malformed" in msg:
        return "permanent"
    if isinstance(exc, (sqlite3.OperationalError, sqlite3.DatabaseError)):
        return "transient"
    return "permanent"


# ---- 只读直读 ----

def _ro_uri(db_path: Path) -> str:
    # Windows 绝对路径 → sqlite URI；特殊字符百分号编码，盘符冒号保留
    return f"file:{quote(db_path.as_posix(), safe='/:')}?mode=ro"


def _connect_ro(db_path: Path, busy_ms: int) -> sqlite3.Connection:
    """mode=ro 连接 + query_only（双保险：即便调用方写了写语句也会被拒）。

    连接级 timeout 设 0：BEGIN 不去等锁（否则 BEGIN 和首条 SELECT 各等
    一次 busy_timeout，等待时间翻倍），等锁策略由 BEGIN 之后设置的
    PRAGMA busy_timeout 统一交给真正的读语句。
    """
    conn = sqlite3.connect(_ro_uri(db_path), uri=True,
                           timeout=0.0, isolation_level=None)
    try:
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def read_live_db(db_path: Path,
                 query_fn: Callable[[sqlite3.Connection], T],
                 *,
                 busy_ms: int | None = None,
                 attempts: int = 3,
                 warnings: list[str] | None = None,
                 warn_prefix: str = "") -> T:
    """在同一个只读事务里执行 query_fn(conn)，返回其结果。

    query_fn 内可做任意多次 SELECT——它们落在同一个读事务里，看到的是
    同一时刻的已提交快照（避免 steps 与 gen_metadata 两次读跨在写入
    中间）。瞬时错误（BUSY/LOCKED/打开失败）退避重试最多 attempts 次；
    永久性错误立即抛 DBSchemaError；重试耗尽抛 DBReadError。

    锁冲突的等待策略：第一次尝试等满 busy_ms（写入方的短事务通常几十
    毫秒内就提交，正常并发读零重试）；一旦失败说明撞上了长锁
    （checkpoint / EXCLUSIVE 事务），后续尝试改用短超时快探 + 退避，
    不再把 busy_ms 等满——否则 5 个库同时锁死一轮刷新要卡十几秒。

    warnings / warn_prefix 保留以兼容调用方签名；本层不再有"降级路径"。
    """
    del warnings, warn_prefix
    first_ms = DEFAULT_BUSY_MS if busy_ms is None else busy_ms
    retry_ms = min(first_ms, RETRY_BUSY_MS)
    err: BaseException | None = None
    for attempt in range(max(1, attempts)):
        wait_ms = first_ms if attempt == 0 else retry_ms
        if attempt:
            bump("ro_retries")
            time.sleep(0.08 * attempt)
        try:
            bump("ro_opens")
            with closing(_connect_ro(db_path, wait_ms)) as conn:
                conn.execute("BEGIN")            # 只读事务：一致的多语句读
                try:
                    conn.execute(f"PRAGMA busy_timeout={wait_ms}")
                    return query_fn(conn)
                finally:
                    try:
                        conn.execute("ROLLBACK")  # 结束读事务，不持锁
                    except sqlite3.Error:
                        pass
        except Exception as exc:                      # noqa: BLE001
            kind = _classify(exc)
            if kind == "non_sqlite":
                raise
            if kind == "permanent":
                bump("schema_errors")
                raise DBSchemaError(str(exc)) from exc
            err = exc                              # transient → 重试
    bump("read_failures")
    _log_debug(f"read failed after {attempts} attempts: {db_path.name} ({err})")
    raise DBReadError(f"只读读取在 {attempts} 次重试后仍失败：{err}")
