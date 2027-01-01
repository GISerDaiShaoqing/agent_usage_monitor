r"""Google Antigravity 分模型用量数据源：只读解析本地会话库。

数据源：`~/.gemini/antigravity/conversations/<cascade id>.db`——每会话一个
SQLite（trajectory），计费真值在 `gen_metadata.data`（protobuf 编码的
GeneratorMetadata）；时间借 `steps.metadata` 里的 CortexStepMetadata
createdAt（Timestamp：1 秒 2 纳秒）——生成 blob 自身不带时间。

字段号对照 metrik（keros68/metrik adapters/antigravity.rs，真库核对）：
  GeneratorMetadata   1 chatModel   2 产出的 step 下标（packed）
  ChatModelMetadata   4 usage（旧形态直挂）  17 retryInfos[]（2 usage,
                      3 error）  19 responseModel  21 modelDisplayName
  ModelUsageStats     2 inputTokens  3 outputTokens  5 cacheReadTokens
                      9 thinkingOutputTokens  10 responseOutputTokens
                      11 responseId
口径（metrik 全样本验证）：
  - inputTokens 已是未缓存口径（上下文增长时 input 回落、cacheRead 接上），
    不再减缓存；
  - outputTokens == thinkingOutputTokens + responseOutputTokens（proto3
    省零值，纯 thinking 也要复核等式）；
  - 每个 retryInfos[].usage 是一次独立调用（失败重试同样烧 token），
    无 retryInfos 的旧行退回 chatModel.usage；
  - 有用量却借不到 step 时间戳的行丢弃并计数告警（metrik 同款），
    范围外（早于 since）属正常过滤，静默跳过；
  - 占位符模型名映射真名，查不到原样保留（表随版本滞后，不猜不丢）。

零侵入 + 零复制：读取统一走 readers/dbread.read_live_db——WAL 库并发
只读直连（不建文件、不 checkpoint、源库零副作用），steps 与
gen_metadata 两次 SELECT 落在同一个只读事务里（不会读到写入中间的
不一致状态）；瞬时锁有限重试，永久性错误直接上报，全程不做任何文件
复制（修复旧版每轮整库拷贝到 %TEMP%\ocgo_* 的磁盘泄漏，且不引入
"裸拷贝读到未提交页"的一致性隐患）。性能：每库按 (size, mtime_ns,
wal 状态) 做变更检测缓存，没变化的库直接复用上次解析出的计费事件
（每轮全量重解析 5+ 个库的 protobuf 太浪费）；读不动的库沿用上次结果
并告警，绝不显示成归零。agy_root 参数供测试注入。
"""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..pricing import normalize_model
from . import dbread
from .zcode_reader import ModelUsageRow, UsageReport

DEFAULT_PROVIDER = "antigravity"
AGY_ROOT = Path.home() / ".gemini" / "antigravity"

# GeneratorMetadata / ChatModelMetadata / ModelUsageStats 字段号
GEN_CHAT_MODEL, GEN_STEP_INDICES = 1, 2
CM_USAGE, CM_RETRY_INFOS = 4, 17
CM_RESPONSE_MODEL, CM_DISPLAY_NAME = 19, 21
RI_USAGE = 2
U_INPUT, U_OUTPUT, U_CACHE_READ = 2, 3, 5
U_THINKING, U_RESPONSE_ID = 9, 11
STEP_TIMESTAMP = 1          # CortexStepMetadata.createdAt（Timestamp 消息）

# 旧版本把真名藏在占位符后面（metrik 同表，查不到原样保留）
_PLACEHOLDER_MODELS = {
    "model_placeholder_m26": "claude-opus-4-6",
    "model_placeholder_m35": "claude-sonnet-4-6",
    "model_placeholder_m36": "gemini-3.1-pro",
    "model_placeholder_m37": "gemini-3.1-pro",
    "model_placeholder_m47": "gemini-3-flash-preview",
    "model_openai_gpt_oss_120b_medium": "gpt-oss-120b-medium",
}


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    val = shift = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")
    raise ValueError("truncated varint")


def _parse_fields(buf: bytes) -> list[tuple[int, object]]:
    """protobuf 线格式 → (字段号, 值) 列表（0→int、2→bytes，其余跳过）。"""
    out: list[tuple[int, object]] = []
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        fno, wt = key >> 3, key & 7
        if wt == 0:
            val, i = _varint(buf, i)
            out.append((fno, val))
        elif wt == 2:
            ln, i = _varint(buf, i)
            if i + ln > len(buf):
                raise ValueError("length out of range")
            out.append((fno, bytes(buf[i:i + ln])))
            i += ln
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        else:
            raise ValueError(f"wire type {wt}")
    return out


def _sub_msgs(fields: list[tuple[int, object]], fno: int):
    for k, v in fields:
        if k == fno and isinstance(v, bytes):
            try:
                yield _parse_fields(v)
            except ValueError:
                continue


def _ints(fields: list[tuple[int, object]], fno: int) -> list[int]:
    """字段号下全部整数（packed varint 的 bytes 也摊开）。"""
    vals: list[int] = []
    for k, v in fields:
        if k != fno:
            continue
        if isinstance(v, int):
            vals.append(v)
        elif isinstance(v, bytes):
            try:
                j = 0
                while j < len(v):
                    x, j = _varint(v, j)
                    vals.append(x)
            except ValueError:
                pass
    return vals


def _str(fields: list[tuple[int, object]], fno: int) -> str | None:
    for k, v in fields:
        if k == fno and isinstance(v, bytes):
            try:
                return v.decode("utf-8")
            except UnicodeDecodeError:
                return None
    return None


def _int_field(fields: list[tuple[int, object]], fno: int) -> int:
    for k, v in fields:
        if k == fno and isinstance(v, int):
            return v
    return 0


def _resolve_model(raw: str | None) -> str:
    if not raw:
        return "unknown"
    return _PLACEHOLDER_MODELS.get(raw.lower(), raw)


def _step_created_ms(conn: sqlite3.Connection) -> dict[int, int]:
    r"""step 下标 → 创建毫秒（steps.metadata 字段 1 的 Timestamp）。

    SQL 层异常不吞：steps 表缺失 / 字段缺失 / 读取异常一律向上抛，
    交给 dbread.read_live_db 的错误分类（缺表等 → DBSchemaError 立即
    上报），上层沿用上次成功缓存——否则会走"无时间戳 → 全部丢弃"
    路径，拿一份空解析结果把有效缓存覆盖掉（统计凭空掉库）。
    单条 blob 的 protobuf 损坏仍按行丢弃计数（与整个 SQL 查询失败
    是两类事：后者传播，前者告警后继续）。
    """
    times: dict[int, int] = {}
    rows = conn.execute(
        "select idx, metadata from steps where metadata is not null")
    for idx, meta in rows:
        if not isinstance(meta, bytes):
            continue
        try:
            step = _parse_fields(meta)
        except ValueError:
            continue
        for ts in _sub_msgs(step, STEP_TIMESTAMP):
            sec = _int_field(ts, 1)
            nanos = _int_field(ts, 2)
            if sec > 0:
                times[idx] = sec * 1000 + nanos // 1_000_000
                break
    return times


def _usage_vector(fields: list[tuple[int, object]]) -> tuple[int, int, int, int]:
    """ModelUsageStats → (inputTokens, cacheReadTokens, outputTokens,
    thinkingOutputTokens)；input 已是未缓存口径，output 含 thinking。"""
    return (_int_field(fields, U_INPUT), _int_field(fields, U_CACHE_READ),
            _int_field(fields, U_OUTPUT), _int_field(fields, U_THINKING))


# ---- 每库事件缓存（变更检测：主库 + -wal 的 size/mtime_ns） ----

# 计费事件元组：(归一化模型, created_ms, 未缓存输入, 缓存读, 输出, 推理)
_EVENT = tuple[str, int, int, int, int, int]


@dataclass
class _ConvEntry:
    """单会话库的解析产物（不剪时间；cutoff 过滤在每次聚合时做）。"""
    events: tuple[_EVENT, ...]
    warnings: tuple[str, ...]
    key: tuple | None = field(default=None, compare=False, repr=False)


_CONV_CACHE: dict[Path, _ConvEntry] = {}
_CONV_CACHE_LOCK = threading.Lock()
_CONV_MAX_ENTRIES = 400       # 会话库个数上界（超出整体清空，下轮按需重建）
_CONV_MAX_EVENTS = 100_000    # 缓存事件总量上界（内存有界，~10MB 量级）


def _stat_key(db_path: Path) -> tuple:
    """变更检测键：主库 (size, mtime_ns) + -wal (size, mtime_ns)。

    WAL 模式下新数据可能只在 -wal 里，必须一并盯（不能只看主库）；
    -shm 每次连接都会动，不参与。0 字节 wal（无任何事务数据，只读
    连接打开 WAL 库时会顺手创建一个）视同无 wal，避免键抖动一轮
    缓存必 miss。checkpoint 后主库增大、wal 截断/消失，键必然变化。
    """
    st = db_path.stat()
    wal = db_path.with_name(db_path.name + "-wal")
    try:
        wst = wal.stat()
        wal_key = (wst.st_size, wst.st_mtime_ns) if wst.st_size > 0 else None
    except OSError:
        wal_key = None
    return (st.st_size, st.st_mtime_ns, wal_key)


def _parse_conversation(db_path: Path) -> tuple[_ConvEntry, list[str]]:
    """解析单个会话库的全部计费事件（metrik 同款口径，不剪时间）。

    返回 (缓存条目, 本次降级/传输提示)。降级提示（如"改用临时副本"）
    只描述本次读取方式，不进缓存——缓存命中的刷新并没有再出快照。
    """
    dropped = 0
    events: list[tuple[str, int, int, int, int, int]] = []

    def _query(conn: sqlite3.Connection) -> None:
        nonlocal dropped
        step_times = _step_created_ms(conn)
        rows = conn.execute(
            "select data from gen_metadata order by idx").fetchall()
        for (data,) in rows:
            if not isinstance(data, bytes) or not data:
                continue
            try:
                gen = _parse_fields(data)
            except ValueError:
                dropped += 1
                continue
            chat = next(_sub_msgs(gen, GEN_CHAT_MODEL), None)
            if chat is None:
                continue                    # 非聊天生成（字段缺失才是）
            model = _resolve_model(_str(chat, CM_RESPONSE_MODEL)
                                   or _str(chat, CM_DISPLAY_NAME))
            created_ms = next((step_times[i]
                               for i in _ints(gen, GEN_STEP_INDICES)
                               if i in step_times), None)
            # 用量来源：retryInfos[] 逐个重试；旧行退回 chatModel.usage
            retries = [r for r in _sub_msgs(chat, CM_RETRY_INFOS)]
            usages: list[list[tuple[int, object]]] = []
            if retries:
                for retry in retries:
                    usage = next(_sub_msgs(retry, RI_USAGE), None)
                    if usage is not None:
                        usages.append(usage)
            elif any(k == CM_USAGE for k, _ in chat):
                usage = next(_sub_msgs(chat, CM_USAGE), None)
                if usage is not None:
                    usages.append(usage)
            for usage in usages:
                inp, cache_read, out, think = _usage_vector(usage)
                if inp + cache_read + out == 0:
                    continue                # 空失败重试/纯零行
                if created_ms is None:
                    dropped += 1            # 有用量却借不到时间，metrik 同弃
                    continue
                events.append((normalize_model(model), int(created_ms),
                               max(0, inp), max(0, cache_read),
                               max(0, out), max(0, think)))

    dbread.read_live_db(db_path, _query)
    entry_warnings: list[str] = []
    if dropped:
        entry_warnings.append(
            f"Antigravity 会话库 {db_path.name}：{dropped} 行损坏或缺"
            f"时间戳，已跳过")
    return _ConvEntry(events=tuple(events),
                      warnings=tuple(entry_warnings))


def _load_conversation(db_path: Path) -> tuple[_ConvEntry | None, list[str]]:
    """缓存命中直接复用；未命中/文件变化才重解析。

    读取失败（瞬时锁死或 schema 变化）一律沿用上次成功结果并告警，
    不把读取失败显示成归零；没有历史结果的库跳过并告警。本层不做
    任何文件复制，磁盘占用与刷新次数无关。
    """
    extra: list[str] = []
    try:
        key = _stat_key(db_path)
    except OSError as exc:
        extra.append(f"Antigravity 会话库 {db_path.name} 状态不可读（{exc}）")
        with _CONV_CACHE_LOCK:
            stale = _CONV_CACHE.get(db_path)
        return (stale if stale is not None else None), extra
    with _CONV_CACHE_LOCK:
        cached = _CONV_CACHE.get(db_path)
        if cached is not None and cached.key == key:
            dbread.bump("conv_cache_hits")
            return cached, extra
    try:
        entry = _parse_conversation(db_path)
        dbread.bump("conv_parses")
    except dbread.DBReadError as exc:
        with _CONV_CACHE_LOCK:
            stale = _CONV_CACHE.get(db_path)
        if stale is not None:
            extra.append(f"Antigravity 会话库 {db_path.name} 暂时不可读"
                         f"（{exc}），沿用上次结果")
            return stale, extra
        extra.append(f"Antigravity 会话库 {db_path.name} 暂时不可读"
                     f"（{exc}），跳过")
        return None, extra
    entry.key = key
    with _CONV_CACHE_LOCK:
        _CONV_CACHE[db_path] = entry
        # 有界：条目数或事件总量超限整体清空（下次刷新按需重建）
        if len(_CONV_CACHE) > _CONV_MAX_ENTRIES or sum(
                len(e.events) for e in _CONV_CACHE.values()) > _CONV_MAX_EVENTS:
            _CONV_CACHE.clear()
    return entry, extra


def read_antigravity_usage(since: datetime | None = None,
                           agy_root: Path | None = None) -> UsageReport:
    """解析 Antigravity 本地会话库，按 (provider, 模型) 聚合。

    agy_root 参数供测试注入，缺省 ~/.gemini/antigravity；conversations/
    缺失时给出跳过告警（桌面端没跑过会话的机器属预期）。只读直连、
    零复制；没变化的库复用缓存解析结果，时间范围过滤每次现算
    （跨日/跨周/滚动窗口的正确性不依赖缓存）。
    """
    report = UsageReport(since=since)
    root = agy_root or AGY_ROOT
    conv_dir = root / "conversations"
    if not conv_dir.is_dir():
        report.warnings.append(
            "未找到 Antigravity 会话库（~/.gemini/antigravity/conversations），"
            "跳过 Antigravity 分模型统计")
        return report
    report.source = str(conv_dir)
    cutoff_ms = int(since.timestamp() * 1000) if since is not None else None
    agg: dict[tuple[str, str], ModelUsageRow] = {}
    dbs = sorted(conv_dir.glob("*.db"))
    for db_path in dbs:
        entry, extra = _load_conversation(db_path)
        report.warnings.extend(extra)
        if entry is None:
            continue
        report.warnings.extend(entry.warnings)
        for nm, created_ms, inp, cache_read, out, think in entry.events:
            if cutoff_ms is not None and created_ms < cutoff_ms:
                continue                # 范围外属正常过滤，静默
            row = agg.get((DEFAULT_PROVIDER, nm))
            if row is None:
                row = agg[(DEFAULT_PROVIDER, nm)] = ModelUsageRow(
                    model=nm, provider=DEFAULT_PROVIDER,
                    source="antigravity")
            row.requests += 1
            row.input_uncached += inp
            row.cache_read += cache_read
            row.output += out
            row.reasoning += think
    with _CONV_CACHE_LOCK:
        current = set(dbs)
        for gone in [p for p in _CONV_CACHE if p not in current]:
            del _CONV_CACHE[gone]       # 删除/改名的会话库同步出缓存
    report.rows = sorted(agg.values(), key=lambda r: r.processed,
                         reverse=True)
    report.total_requests = sum(r.requests for r in report.rows)
    return report
