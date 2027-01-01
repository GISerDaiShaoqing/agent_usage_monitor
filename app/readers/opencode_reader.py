"""OpenCode 用量数据源（次要）：只读解析 ~/.local/share/opencode/opencode.db。

schema 兼容两个版本线（统计口径都是 assistant 行 data JSON 里的 tokens）：
- 1.x（如 1.19.5）主表 message(id, session_id, time_created, time_updated, data)：
  无 type 列，角色与模型平铺在 data——role、providerID、modelID、
  tokens{input, output, reasoning, cache{read, write}}、time{created, completed}
- 2.x（如 2.0.6 预览）主表 session_message(id, session_id, type, seq, ...)：
  type 列区分角色，assistant 行 data.model = {id, providerID}，tokens/time 同形
取表规则：非空的 message 优先，否则用 session_message（1.19.5 里它是空壳
过渡表，两种主表并存时也不会双计）。

读取统一走 dbread.read_live_db（只读直连 + 有限重试，全程零文件复制；
修复旧版 ocgo_oc_* 临时副本泄漏，且不引入裸拷贝的一致性隐患）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from ..backend_route import route_backend_prefix
from ..config import OPENCODE_DB_CANDIDATES
from ..pricing import normalize_model
from . import dbread
from .zcode_reader import ModelUsageRow, UsageReport


def read_opencode_usage(
    since: datetime | None = None,
    pricing=None,
) -> UsageReport:
    """解析 assistant 消息的 tokens 字段，按模型聚合。"""
    report = UsageReport(since=since)
    db_path = next((p for p in OPENCODE_DB_CANDIDATES if p.exists()), None)
    if db_path is None:
        report.warnings.append("未找到 opencode.db，跳过 OpenCode 数据源")
        return report
    report.source = str(db_path)

    cutoff_ms: int | None = None
    if since is not None:
        cutoff_ms = int(since.timestamp() * 1000)

    def _query(conn: sqlite3.Connection) -> tuple[list[ModelUsageRow], int]:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "message" in tables and conn.execute(
                "SELECT 1 FROM message LIMIT 1").fetchone():
            table, role_in_data = "message", True       # 1.x 主表
        elif "session_message" in tables:
            table, role_in_data = "session_message", False  # 2.x 主表
        elif "message" in tables:
            table, role_in_data = "message", True          # 空壳兜底
        else:
            report.warnings.append("opencode.db 没有 message/session_message 表，跳过")
            return [], 0

        agg: dict[tuple[str, str], ModelUsageRow] = {}
        cur = conn.execute(
            f"SELECT session_id, time_created, data FROM {table}")
        for _sid, _tc, data_raw in cur:
            try:
                data = json.loads(data_raw or "{}")
            except json.JSONDecodeError:
                continue
            if role_in_data and data.get("role") != "assistant":
                continue
            # 时间过滤：优先 data.time.completed/created (ms)
            ts = ((data.get("time", {}) or {}).get("completed")
                  or (data.get("time", {}) or {}).get("created"))
            if not isinstance(ts, (int, float)):
                continue
            if cutoff_ms is not None and ts < cutoff_ms:
                continue
            model = (data.get("model") or {})
            model_id = model.get("id") or (data.get("modelID") or "unknown")
            provider = str(model.get("providerID")
                           or data.get("providerID") or "opencode")
            # magpie 类网关行按模型前缀重归属并剥前缀
            provider, model_id = route_backend_prefix(provider, model_id)
            tokens = (data.get("tokens") or {})
            cache = (tokens.get("cache") or {})
            cache_r = max(0, int(cache.get("read") or 0))
            cache_w = max(0, int(cache.get("write") or 0))
            inp = max(0, int(tokens.get("input") or 0))
            out = max(0, int(tokens.get("output") or 0))

            key_model = normalize_model(model_id)
            key = (str(provider), key_model)
            row = agg.get(key)
            if row is None:
                row = agg[key] = ModelUsageRow(
                    model=key_model, provider=str(provider),
                    source="opencode")
            row.input_uncached += max(0, inp - cache_r - cache_w)
            row.cache_read += cache_r
            row.cache_write += cache_w
            row.output += out
            row.reasoning += max(0, int(tokens.get("reasoning") or 0))
            row.requests += 1
        rows = sorted(agg.values(), key=lambda r: r.processed, reverse=True)
        return rows, sum(r.requests for r in rows)

    try:
        report.rows, report.total_requests = dbread.read_live_db(db_path, _query)
    except dbread.DBReadError as exc:
        report.warnings.append(f"opencode.db 暂时不可读：{exc}")
    return report
