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

另有 ChatGPT Plus 额度窗口读取（read_codex_rate_limits），两条线：
- **实时线（Codex app-server 本地 IPC）**：Codex Desktop（0.179.0-alpha
  实测）写 rollout 的 rate_limits 全 null 且无任何本地数值缓存，但本地
  app-server（stdio JSON-RPC）的 account/rateLimits/read 实时返回与扩展
  界面同源的窗口数据（usedPercent/resetsAt camelCase）。拉起 codex 二进制
  问一次即得；凭据由 codex 自理，本工具不经手任何 token（响应只有额度
  数值），出错静默回退本地线。
- **本地线（rollout 兜底）**：event_msg/token_count 行 payload 自带
  rate_limits（codex 0.177.x 实测挂 payload.rate_limits；老构建在
  payload.info.rate_limits，两处兼容）。primary 300 分钟 = 5 小时窗口、
  secondary 10080 分钟 = 每周窗口，含 used_percent 与 resets_at Unix 秒；
  rate_limit_reached_type/plan_type 也在 rate_limits 对象内。会话会被
  续写（文件 mtime 序 ≠ 事件时间序），跨全部文件取"带真实窗口的最新
  事件"，mtime 早于当前最优事件时间的文件提前剪枝。
"""
from __future__ import annotations

import base64
import json
import os
import time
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
    codex_routed: set[str] = set()   # 模型 id 带 codex/ 前缀（网关按后端路由）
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
                        if m.startswith("codex/"):
                            # magpie 类本地网关按后端前缀路由模型（codex/ =
                            # chatgpt.com/backend-api/codex，计 ChatGPT Plus，
                            # 与扩展界面同一额度池）；展示剥前缀，与直连
                            # Codex 的同名行合并
                            bare = m[len("codex/"):]
                            codex_routed.add(norm(bare) if norm is not None
                                             else bare)
                            m = bare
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
    # plan_type 缺失（网关代写 rollout，如 magpie 全 null 占位）时按模型
    # 路由前缀兜底：codex/ 前缀 = ChatGPT Codex 后端 = Plus 计费。
    for row in file_agg.values():
        if row.model in plus_models or row.model in codex_routed:
            target_provider = "openai"
        else:
            target_provider = row.provider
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


# ---- 实时线：Codex app-server 本地 IPC ----
# Codex Desktop（0.179.0-alpha 实测）rollout 的 rate_limits 全 null 且本地
# 无数值缓存，但本地 app-server（stdio JSON-RPC）account/rateLimits/read
# 实时返回与扩展界面同源的窗口（usedPercent/resetsAt，camelCase）。凭据由
# codex 自理，本工具不经手任何 token；失败静默回退 rollout 本地线。

_APP_SERVER_INIT = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                    "params": {"clientInfo": {"name": "DaiPulse",
                                              "title": "DaiPulse",
                                              "version": "0"}}}
_APP_SERVER_READY = {"jsonrpc": "2.0", "method": "initialized", "params": {}}
_APP_SERVER_READ = {"jsonrpc": "2.0", "id": 1,
                    "method": "account/rateLimits/read", "params": {}}


def _codex_app_server_cmd() -> str | None:
    """codex 二进制发现：config 覆盖 → VS Code 扩展自带（Desktop 同款，
    实测支持该 RPC）→ npm 全局平台二进制 → PATH。找不到返回 None。"""
    from ..config import get_codex_app_server_cmd
    explicit = get_codex_app_server_cmd()
    if explicit:
        return explicit
    home = Path.home()
    try:
        ext_base = home / ".vscode" / "extensions"
        if ext_base.is_dir():
            for d in sorted(ext_base.glob("openai.chatgpt-*"), reverse=True):
                exe = d / "bin" / "windows-x86_64" / "codex.exe"
                if exe.is_file():
                    return str(exe)
        npm_codex = (home / "AppData" / "Roaming" / "npm" / "node_modules"
                     / "@openai" / "codex")
        if npm_codex.is_dir():
            for exe in sorted(npm_codex.rglob("codex*.exe")):
                if exe.is_file():
                    return str(exe)
    except OSError:
        pass
    import shutil
    return shutil.which("codex") or None


def _app_server_rate_limits(exe: str, timeout: float = 15.0) -> dict | None:
    """拉起 codex app-server 问一次 account/rateLimits/read，返回
    result.rateLimits；协议/超时/进程失败 → None。载荷不打印不落盘。"""
    import queue
    import subprocess
    import threading
    kwargs = {}
    if os.name == "nt":
        # widget 在 pythonw 下运行：不闪控制台窗口
        kwargs["creationflags"] = 0x08000000          # CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(
            [exe, "app-server"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", **kwargs)
    except OSError:
        return None
    lines: "queue.Queue[str]" = queue.Queue()

    def _pump() -> None:
        try:
            for line in proc.stdout:
                lines.put(line)
        except OSError:
            pass

    threading.Thread(target=_pump, daemon=True).start()
    result: dict | None = None

    def _send(obj) -> None:
        try:
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()
        except OSError:
            pass

    try:
        _send(_APP_SERVER_INIT)
        _send(_APP_SERVER_READY)
        _send(_APP_SERVER_READ)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                line = lines.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == 1:
                res = msg.get("result")
                if isinstance(res, dict) and isinstance(
                        res.get("rateLimits"), dict):
                    result = res["rateLimits"]
                break
    finally:
        try:
            proc.kill()
        except OSError:
            pass
    return result


def _windows_from_rate_limits(rl: dict) -> dict[str, WindowUsage]:
    """rate_limits（rollout snake / app-server camel 两形态）→ 额度窗口。
    primary → rolling"5 小时"，secondary → weekly"每周"；限流判定用
    rate_limit_reached_type（credits 内嵌兼容）或 used_percent≥100。"""
    def pick(d, *names):
        for n in names:
            v = d.get(n)
            if v is not None:
                return v
        return None

    reached = str(pick(rl, "rate_limit_reached_type", "rateLimitReachedType")
                  or (rl.get("credits") or {}).get(
                      "rate_limit_reached_type") or "")
    windows: dict[str, WindowUsage] = {}
    for slots, key in ((("primary",), "rolling"),
                       (("secondary",), "weekly")):
        raw = next((rl.get(s) for s in slots
                    if isinstance(rl.get(s), dict)), None)
        if raw is None:
            continue
        try:
            used = float(pick(raw, "used_percent", "usedPercent") or 0.0)
        except (TypeError, ValueError):
            continue
        resets = pick(raw, "resets_at", "resetsAt", "resetAt")
        try:
            resets_at = (datetime.fromtimestamp(resets, tz=timezone.utc)
                         if resets else None)
        except (TypeError, ValueError, OSError, OverflowError):
            resets_at = None
        windows[key] = WindowUsage(
            name=key, label=WINDOW_LABELS.get(key, key),
            status="rate-limited" if (reached or used >= 100.0) else "ok",
            used_percent=used, resets_at=resets_at)
    return windows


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
    """ChatGPT Plus 额度快照：优先本地 app-server 实时值（_app_server_
    rate_limits，Codex Desktop 下 rollout 全 null 时唯一新鲜源），失败
    回退 rollout 兜底——primary（300 分钟）→ rolling "5 小时"，
    secondary（10080 分钟）→ weekly "每周"；限流判定用 credits.
    rate_limit_reached_type 或 used_percent≥100。数据新鲜度 = 数据真实
    时点：app-server 线为当下，rollout 线取事件 timestamp（UI 据此标
    延迟）；快照 note 附 auth.json id_token 里的 Plus 月度订阅到期日。

    rollout 兜底的文件选取：会话会被续写（Codex Desktop 实测），老
    rollout 文件的 mtime 可以比内容里最新事件还新，mtime 顺序 ≠ 事件
    时间序——按 mtime 逐文件取"文件内时间戳最新事件"，跨文件保留全局
    ts 最大者；某文件 mtime 已早于当前最优 ts 时，后续文件不可能有更新
    事件，提前收工（剪枝）。Codex Desktop 0.179.0-alpha.5.1 的
    token_count 把 rate_limits 写成全 null 占位（primary/secondary/
    plan_type 全空），照常跳过——此时快照只能停在最近一次带真实窗口的
    事件上，UI 会如实标注延迟。
    """
    now = datetime.now(timezone.utc)

    # 实时线：本地 codex app-server（Desktop 下唯一新鲜源）；
    # 无二进制/协议失败/超时 → 静默走 rollout 兜底
    exe = _codex_app_server_cmd()
    if exe:
        rl_live = _app_server_rate_limits(exe)
        if isinstance(rl_live, dict):
            plan_type_live = (rl_live.get("planType")
                              or rl_live.get("plan_type"))
            windows = _windows_from_rate_limits(rl_live)
            if windows and plan_type_live in (None, "", "plus"):
                return QuotaSnapshot(
                    windows=windows, fetched_at=now,
                    note=_subscription_note(auth_json))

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

    best: dict | None = None          # 全局 ts 最新的通过事件
    best_ts = None
    for fp in files[:max(1, max_files)]:
        event = _latest_rate_limit_event(fp)
        if event is not None:
            rl = event["rate_limits"]
            provider = event.get("provider", "codex")
            # ChatGPT Plus 额度按 rate_limits.plan_type=plus 识别；无 plan_type
            # 的 OpenAI 会话兼容读取。session_meta provider 本身不能代表套餐归属。
            plan_type = rl.get("plan_type")
            if plan_type == "plus" or (
                    provider.startswith("openai") and not plan_type):
                ts = event.get("ts")
                if best is None or (ts is not None and (
                        best_ts is None or ts > best_ts)):
                    best, best_ts = event, ts
        # 剪枝：后续文件 mtime 只会更老，事件 ts ≤ 文件 mtime，
        # 不可能比当前最优 ts 更新（5 秒余量防写盘时钟毛刺）
        if best_ts is not None:
            try:
                if fp.stat().st_mtime < best_ts.timestamp() - 5:
                    break
            except OSError:
                pass
    if best is None:
        return QuotaSnapshot(windows={}, fetched_at=now, error=_NO_RATE_LIMITS)
    windows = _windows_from_rate_limits(best["rate_limits"])
    if windows:
        return QuotaSnapshot(
            windows=windows,
            fetched_at=best.get("ts") or now,
            note=_subscription_note(auth_json))
    return QuotaSnapshot(windows={}, fetched_at=now, error=_NO_RATE_LIMITS)
