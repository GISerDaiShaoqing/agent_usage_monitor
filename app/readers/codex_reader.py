"""Codex CLI 用量数据源（可选）：只读解析 ~/.codex/sessions 的 rollout 会话记录。

Codex（Windows 原生安装）每个会话写一条
~/.codex/sessions/YYYY/MM/DD/rollout-<时间>-<uuid>.jsonl：
- token_usage_record（codex 0.16x+）每条对应一次请求，payload.usage 为
  该次 token 消耗，顶层 timestamp 用于按时间过滤；
- 老版本没有该记录，退回 event_msg/token_count：info.total_token_usage
  为会话累计，先把相邻事件做差还原每次请求的增量再统计；
- 模型名取该记录之前最近的 turn_context（payload.model），会话中途
  /model 切换据此逐段归属。
provider 取各 rollout 的 session_meta.model_provider（旧记录缺字段时为
"codex"）。responses API 的 input 含缓存，与 metrik 同口径：
input_uncached = input_tokens - cached_input_tokens - cache_write_input_tokens。

另有 ChatGPT Plus 额度窗口读取（read_codex_rate_limits）：每回合
event_msg/token_count 行的 payload 自带 rate_limits（codex 0.177.x 实测
挂在 payload.rate_limits；老构建在 payload.info.rate_limits，两处兼容。
primary 300 分钟 = 5 小时窗口、secondary 10080 分钟 = 每周窗口，含
used_percent 与 resets_at Unix 秒；rate_limit_reached_type/plan_type 也
在 rate_limits 对象内），纯本地读取，零网络请求，用作 chatgpt-plus 套餐页。
"""
from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path

from ..config import CODEX_AUTH_CANDIDATES, CODEX_SESSION_CANDIDATES
from ..pricing import normalize_model
from ..zen_client import WINDOW_LABELS, QuotaSnapshot, WindowUsage
from .zcode_reader import ModelUsageRow, UsageReport

_NO_RATE_LIMITS = "未找到 Codex 会话的额度记录（需 ChatGPT Plus 且 Codex 跑过会话）"

_USAGE_FIELDS = (
    "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
    "output_tokens", "reasoning_output_tokens",
)

# 文件级 mtime 过滤余量：长会话跨天写入，晚于会话开始
_MTIME_MARGIN = 48 * 3600


def _subscription_note(auth_json: Path | None = None) -> str:
    """auth.json id_token claims 里的 Plus 订阅周期 → 到期注记（纯本地）。

    JWT 三段式取 payload（claims 非凭据）；解析失败/字段缺失返回 ""。
    Codex 每次运行会自动续签 auth.json，该日期随登录态保持最新。
    """
    path = auth_json or next(
        (p for p in CODEX_AUTH_CANDIDATES if p.exists()), None)
    if path is None:
        return ""
    try:
        tokens = (json.loads(path.read_text(encoding="utf-8"))
                  .get("tokens") or {})
        payload_b64 = str(tokens.get("id_token") or "").split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_b64))
        auth_claim = claims.get("https://api.openai.com/auth") or {}
        until = auth_claim.get("chatgpt_subscription_active_until")
        if not until:
            return ""
        dt = datetime.fromisoformat(str(until))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        days = int(max(0, (dt - datetime.now(timezone.utc))
                       .total_seconds()) // 86400)
        return (f"Plus 订阅 {dt.astimezone().strftime('%Y-%m-%d %H:%M')} 到期"
                f"（剩 {days} 天）")
    except (OSError, ValueError, json.JSONDecodeError, IndexError,
            KeyError, TypeError):
        return ""


def _add_usage(row: ModelUsageRow, usage: dict) -> None:
    inp = max(0, int(usage.get("input_tokens") or 0))
    cache_r = max(0, int(usage.get("cached_input_tokens") or 0))
    cache_w = max(0, int(usage.get("cache_write_input_tokens") or 0))
    row.input_uncached += max(0, inp - cache_r - cache_w)
    row.cache_read += cache_r
    row.cache_write += cache_w
    row.output += max(0, int(usage.get("output_tokens") or 0))
    row.reasoning += max(0, int(usage.get("reasoning_output_tokens") or 0))


def _row_for(agg: dict, model: str, provider: str = "codex") -> ModelUsageRow:
    key = (provider, model)
    row = agg.get(key)
    if row is None:
        row = agg[key] = ModelUsageRow(
            model=model, provider=provider, source="codex")
    return row


def _parse_ts(rec: dict) -> datetime | None:
    raw = rec.get("timestamp")
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _parse_rollout(fp: Path, since: datetime | None,
                   agg: dict[tuple[str, str], ModelUsageRow],
                   warnings: list[str], norm=None) -> None:
    """单条 rollout：token_usage_record 优先，无则 token_count 做差。

    norm 为模型名归一化函数（pricing 传入时启用，如 auto/gpt-6-luna →
    gpt-6-luna 并行合并）。
    """
    model = ""
    provider = "codex"  # 旧 rollout 缺 model_provider 时保留原 opencode-go 归属
    file_agg: dict[tuple[str, str], ModelUsageRow] = {}
    plus_models: set[str] = set()
    prev_total: dict | None = None
    saw_record = False
    try:
        fh = fp.open(encoding="utf-8", errors="replace")
    except OSError as exc:
        warnings.append(f"Codex 会话文件打开失败（{exc}）")
        return
    with fh:
        try:
            for line in fh:
                # 廉价预过滤：会话行包含 assistant 全文，避免整文件逐行 json 解析
                if ("token_usage_record" not in line
                        and '"token_count"' not in line
                        and '"turn_context"' not in line
                        and '"session_meta"' not in line):
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                rtype = rec.get("type")
                if rtype == "session_meta":
                    provider = str((rec.get("payload") or {}).get(
                        "model_provider") or "codex")
                elif rtype == "turn_context":
                    m = str((rec.get("payload") or {}).get("model") or "")
                    if m:
                        model = norm(m) if norm is not None else m
                elif rtype == "token_usage_record":
                    saw_record = True
                    ts = _parse_ts(rec)
                    usage = (rec.get("payload") or {}).get("usage") or {}
                    if not usage:
                        continue
                    if since is None or ts is None or ts >= since:
                        row = _row_for(file_agg, model or "unknown", provider)
                        _add_usage(row, usage)
                        row.requests += 1
                elif rtype == "event_msg" and (rec.get("payload") or {}).get(
                        "type") == "token_count":
                    payload = rec.get("payload") or {}
                    info = payload.get("info") or {}
                    rate_limits = payload.get("rate_limits") or info.get(
                        "rate_limits") or {}
                    if (model and isinstance(rate_limits, dict)
                            and rate_limits.get("plan_type") == "plus"):
                        plus_models.add(model)
                    if saw_record:      # 新版本：token_usage_record 已逐请求计数
                        continue
                    total = info.get("total_token_usage")
                    if not isinstance(total, dict):
                        continue
                    base = prev_total or {}
                    delta = {f: max(0, int(total.get(f) or 0) - int(base.get(f) or 0))
                             for f in _USAGE_FIELDS}
                    ts = _parse_ts(rec)
                    prev_total = total
                    if since is None or ts is None or ts >= since:
                        row = _row_for(file_agg, model or "unknown", provider)
                        _add_usage(row, delta)
                        row.requests += 1
        except (json.JSONDecodeError, OSError) as exc:
            warnings.append(f"Codex 会话解析中断（{fp.name}: {exc}）")

    # rate_limits.plan_type 是模型实际订阅归属信号，比 session_meta 的
    # provider 更具体：Codex 可在同一会话中混用 Plus 与自定义 provider。
    for row in file_agg.values():
        target_provider = "openai" if row.model in plus_models else row.provider
        dst = _row_for(agg, row.model, target_provider)
        dst.requests += row.requests
        dst.errors += row.errors
        dst.input_uncached += row.input_uncached
        dst.cache_read += row.cache_read
        dst.cache_write += row.cache_write
        dst.output += row.output
        dst.reasoning += row.reasoning
        dst.duration_ms += row.duration_ms


def read_codex_usage(
    since: datetime | None = None,
    sessions_dir: Path | None = None,
    pricing=None,
) -> UsageReport:
    """解析 rollout 会话，按模型聚合。since=None = 全部历史。

    sessions_dir 参数供测试注入，缺省用 config 的候选目录；
    pricing 传入时模型名按价目表同款规则归一（auto/ 路由前缀剥掉）。
    """
    report = UsageReport(since=since)
    if sessions_dir is None:
        sessions_dir = next(
            (p for p in CODEX_SESSION_CANDIDATES if p.is_dir()), None)
    if sessions_dir is None or not sessions_dir.is_dir():
        report.warnings.append(
            "未找到 Codex 会话目录（~/.codex/sessions），跳过 Codex 数据源")
        return report
    report.source = str(sessions_dir)

    norm = normalize_model if pricing is not None else None

    cutoff_ts = since.timestamp() if since else None
    try:
        files = sorted(sessions_dir.rglob("rollout-*.jsonl"))
    except OSError as exc:
        report.warnings.append(f"Codex 会话目录不可读（{exc}）")
        return report

    agg: dict[tuple[str, str], ModelUsageRow] = {}
    for fp in files:
        try:
            mtime = fp.stat().st_mtime
        except OSError:
            continue
        if cutoff_ts is not None and mtime < cutoff_ts - _MTIME_MARGIN:
            continue
        _parse_rollout(fp, since, agg, report.warnings, norm)

    report.rows = sorted(agg.values(),
                         key=lambda r: r.processed, reverse=True)
    report.total_requests = sum(r.requests for r in report.rows)
    return report


def _latest_rate_limit_event(fp: Path) -> dict | None:
    """单条 rollout 里时间戳最新的带 rate_limits 的 token_count 事件。

    rate_limits 位置：codex 0.177.x 实测在 payload.rate_limits，老构建
    在 payload.info.rate_limits（两处兼容）。返回 {"ts": datetime,
    "rate_limits": dict, "provider": model_provider}；没有则 None。
    """
    best: dict | None = None
    best_ts: datetime | None = None
    provider = "codex"
    try:
        fh = fp.open(encoding="utf-8", errors="replace")
    except OSError:
        return None
    with fh:
        try:
            for line in fh:
                if '"token_count"' not in line and '"session_meta"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") == "session_meta":
                    provider = str((rec.get("payload") or {}).get(
                        "model_provider") or "codex")
                    continue
                if rec.get("type") != "event_msg":
                    continue
                payload = rec.get("payload") or {}
                if payload.get("type") != "token_count":
                    continue
                rl = payload.get("rate_limits")
                if not isinstance(rl, dict):
                    rl = (payload.get("info") or {}).get("rate_limits")
                if not isinstance(rl, dict) or not (
                        isinstance(rl.get("primary"), dict)
                        or isinstance(rl.get("secondary"), dict)):
                    continue
                plan_type = rl.get("plan_type")
                if plan_type != "plus" and not (
                        provider.startswith("openai") and not plan_type):
                    continue
                ts = _parse_ts(rec)
                if best is None or (ts is not None
                                    and (best_ts is None or ts >= best_ts)):
                    best = {"ts": ts, "rate_limits": rl,
                            "provider": provider}
                    best_ts = ts
        except OSError:
            return best
    return best


def read_codex_rate_limits(
    sessions_dir: Path | None = None,
    max_files: int = 20,
    auth_json: Path | None = None,
) -> QuotaSnapshot:
    """最新一条 token_count 事件的 rate_limits → ChatGPT Plus 额度快照。

    primary（300 分钟）→ rolling "5 小时"，secondary（10080 分钟）→
    weekly "每周"；限流判定用 credits.rate_limit_reached_type 或
    used_percent≥100。数据新鲜度 = 最近一次 Codex 会话写入的值：
    fetched_at 取该事件的 timestamp（数据真实时点，UI 据此标延迟）；
    快照 note 附 auth.json id_token 里的 Plus 月度订阅到期日。
    """
    now = datetime.now(timezone.utc)
    if sessions_dir is None:
        sessions_dir = next(
            (p for p in CODEX_SESSION_CANDIDATES if p.is_dir()), None)
    if sessions_dir is None or not sessions_dir.is_dir():
        return QuotaSnapshot(windows={}, fetched_at=now, error=_NO_RATE_LIMITS)
    try:
        files = sorted(sessions_dir.rglob("rollout-*.jsonl"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError as exc:
        return QuotaSnapshot(
            windows={}, fetched_at=now,
            error=f"Codex 会话目录不可读（{exc}）")

    for fp in files[:max(1, max_files)]:
        event = _latest_rate_limit_event(fp)
        if event is None:
            continue
        rl = event["rate_limits"]
        provider = event.get("provider", "codex")
        # ChatGPT Plus 额度按 rate_limits.plan_type=plus 识别；无 plan_type
        # 的 OpenAI 会话兼容读取。session_meta provider 本身不能代表套餐归属。
        plan_type = rl.get("plan_type")
        if plan_type != "plus" and not (
                provider.startswith("openai") and not plan_type):
            continue
        # 限流标记：0.177.x 在 rate_limits.rate_limit_reached_type，
        # 老构建在 rate_limits.credits.rate_limit_reached_type
        reached = str(rl.get("rate_limit_reached_type")
                      or (rl.get("credits") or {}).get(
                          "rate_limit_reached_type") or "")
        windows: dict[str, WindowUsage] = {}
        for slot, key in (("primary", "rolling"), ("secondary", "weekly")):
            raw = rl.get(slot)
            if not isinstance(raw, dict):
                continue
            try:
                used = float(raw.get("used_percent") or 0.0)
            except (TypeError, ValueError):
                continue
            resets = raw.get("resets_at")
            try:
                resets_at = (datetime.fromtimestamp(resets, tz=timezone.utc)
                             if resets else None)
            except (TypeError, ValueError, OSError, OverflowError):
                resets_at = None
            windows[key] = WindowUsage(
                name=key, label=WINDOW_LABELS.get(key, key),
                status="rate-limited" if (reached or used >= 100.0) else "ok",
                used_percent=used, resets_at=resets_at)
        if windows:
            return QuotaSnapshot(
                windows=windows,
                fetched_at=event.get("ts") or now,
                note=_subscription_note(auth_json))
    return QuotaSnapshot(windows={}, fetched_at=now, error=_NO_RATE_LIMITS)
