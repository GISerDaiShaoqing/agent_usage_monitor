"""Google Antigravity 分模型用量数据源：只读解析本地会话库。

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
零侵入：拷库到临时目录只读打开（复用 zcode_reader 的拷贝兜底），只记
token 与模型名，不含对话内容。agy_root 参数供测试注入。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from ..pricing import normalize_model
from .zcode_reader import ModelUsageRow, UsageReport, _copy_and_open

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
    """step 下标 → 创建毫秒（steps.metadata 字段 1 的 Timestamp）。"""
    times: dict[int, int] = {}
    try:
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
    except sqlite3.Error:
        pass
    return times


def _usage_vector(fields: list[tuple[int, object]]) -> tuple[int, int, int, int]:
    """ModelUsageStats → (inputTokens, cacheReadTokens, outputTokens,
    thinkingOutputTokens)；input 已是未缓存口径，output 含 thinking。"""
    return (_int_field(fields, U_INPUT), _int_field(fields, U_CACHE_READ),
            _int_field(fields, U_OUTPUT), _int_field(fields, U_THINKING))


def _parse_conversation(db_path: Path, cutoff_ms: int | None,
                        agg: dict[tuple[str, str], ModelUsageRow],
                        warnings: list[str]) -> None:
    """解析单个会话库：gen_metadata 逐行 → 计费事件（metrik 同款口径）。"""
    try:
        conn = _copy_and_open(db_path)
    except (sqlite3.Error, OSError) as exc:
        warnings.append(f"Antigravity 会话库 {db_path.name} 打开失败：{exc}")
        return
    try:
        step_times = _step_created_ms(conn)
        try:
            rows = conn.execute(
                "select data from gen_metadata order by idx").fetchall()
        except sqlite3.Error:
            return
        dropped = 0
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
                if cutoff_ms is not None and created_ms < cutoff_ms:
                    continue                # 范围外属正常过滤，静默
                nm = normalize_model(model)
                row = agg.get((DEFAULT_PROVIDER, nm))
                if row is None:
                    row = agg[(DEFAULT_PROVIDER, nm)] = ModelUsageRow(
                        model=nm, provider=DEFAULT_PROVIDER,
                        source="antigravity")
                row.requests += 1
                row.input_uncached += max(0, inp)
                row.cache_read += max(0, cache_read)
                row.output += max(0, out)
                row.reasoning += max(0, think)
        if dropped:
            warnings.append(
                f"Antigravity 会话库 {db_path.name}：{dropped} 行损坏或缺"
                f"时间戳，已跳过")
    finally:
        conn.close()


def read_antigravity_usage(since: datetime | None = None,
                           agy_root: Path | None = None) -> UsageReport:
    """解析 Antigravity 本地会话库，按 (provider, 模型) 聚合。

    agy_root 参数供测试注入，缺省 ~/.gemini/antigravity；conversations/
    缺失时给出跳过告警（桌面端没跑过会话的机器属预期）。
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
    for db_path in sorted(conv_dir.glob("*.db")):
        _parse_conversation(db_path, cutoff_ms, agg, report.warnings)
    report.rows = sorted(agg.values(), key=lambda r: r.processed,
                         reverse=True)
    report.total_requests = sum(r.requests for r in report.rows)
    return report
