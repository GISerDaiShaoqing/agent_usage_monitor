"""Google Antigravity 订阅额度：本地语言服务器 RPC（零凭据）。

Antigravity 桌面端（Electron + Go 语言服务器 LS）的订阅额度真值由 LS
实时向 Google 后端（daily-cloudcode-pa.googleapis.com 的
v1internal:retrieveUserQuota(Summary)）拉取，本地磁盘不落任何配额数据；
唯一通道是 LS 的本地 HTTP 服务——Google 凭据始终由 LS 持有，监测器只连
127.0.0.1，零凭据经手（流量等价于在 Antigravity 里打开一次
Models & Usage 页）。

  1) 实例发现：~/.gemini/antigravity/daemon/hub_<port>.json（LS 每次启动
     重写一份，含 pid/httpPort/httpsPort/csrfToken/lsVersion），按 mtime
     新→旧逐个试，连接失败（含 LS 已退出的陈旧文件）自然落下一个
  2) 请求：POST /exa.language_server_pb.LanguageServerService/
     RetrieveUserQuotaSummary，头 X-Codeium-Csrf-Token，体 {}
     （GetUserQuotaSummary 在 LS 2.43.1 上 501 unimplemented）
  3) 响应归一：response.groups[].buckets[]，见 _windows_from_quota_summary

窗口语义（与官方内置 plans-and-billing.md 同源）：个人订阅为 5 小时 +
每周双窗口；Gemini 池与第三方 Claude/GPT 池（3p-*）按窗口合并为一条
主窗口 + subs 池分项——渲染层逐池画分条，剩余列显示"剩余G%/3P%"
（前 Gemini 后 Claude/GPT）。两池重置时间线可能分叉（模型重置后实测
5h 差 3 小时、每周差 5 天）：主窗口 resets_at 取最早到期池，subs 各带
自身 reset 供 TUI 逐池分列。LS 未运行（桌面端没开）时无数据源 →
快照报"未运行"。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from .zen_client import WINDOW_LABELS, QuotaSnapshot, WindowUsage

DAEMON_DIR = Path.home() / ".gemini" / "antigravity" / "daemon"
_RPC_PATH = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
_TIMEOUT = 5.0        # 单实例请求超时
_MAX_INSTANCES = 4    # 最多试 N 个 hub 实例，防止陈旧文件堆积拖慢轮询

# 窗口名归一：window 字段 / bucketId 里的窗口标记 → 主窗口 key
_WINDOW_MARKS = (("5h", "rolling"), ("weekly", "weekly"), ("monthly", "monthly"))
# 池顺序与标签：bucketId 首段；gemini 主池排最前，3p 次之，未知殿后。
# 标签用等长简写（Gem / C/G）——小部件/TUI 池分条的条形起点按标签宽度
# 对齐，等长标签保证两池分条完全齐排
_POOL_ORDER = {"gemini": 0, "3p": 1}
_POOL_LABEL = {"gemini": "Gem", "3p": "C/G"}


def _bucket_id(bucket: dict) -> str:
    for k in ("bucketId", "bucket_id", "id", "name"):
        v = bucket.get(k)
        if v:
            return str(v)
    return ""


def _bucket_window(bucket: dict) -> str:
    """窗口 key 归一：window 字段优先，bucketId 标记兜底，其余原样。"""
    w = str(bucket.get("window") or bucket.get("window_seconds") or "")
    for mark, name in _WINDOW_MARKS:
        if mark in w:
            return name
    bid = _bucket_id(bucket)
    for mark, name in _WINDOW_MARKS:
        if mark in bid:
            return name
    return w or bid or "unknown"


def _bucket_remaining(bucket: dict) -> float | None:
    """剩余百分比 0-100：fraction(0-1) 换算，percent 直用；缺字段返回 None。"""
    for k in ("remainingFraction", "remaining_fraction"):
        v = bucket.get(k)
        if isinstance(v, (int, float)):
            return max(0.0, min(100.0, float(v) * 100.0))
    for k in ("remaining_percent", "remainingPercent"):
        v = bucket.get(k)
        if isinstance(v, (int, float)):
            return max(0.0, min(100.0, float(v)))
    return None


def _bucket_resets(bucket: dict) -> datetime | None:
    for k in ("resetTime", "reset_time"):
        v = bucket.get(k)
        if isinstance(v, str) and v:
            try:
                dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    for k in ("reset_in_seconds", "resetInSeconds"):
        v = bucket.get(k)
        if isinstance(v, (int, float)):
            return datetime.now(timezone.utc) + timedelta(seconds=float(v))
    return None


def _pool_label(tag: str, group: dict) -> str:
    return _POOL_LABEL.get(tag) or str(group.get("displayName") or tag or "其他")


def _windows_from_quota_summary(data: dict) -> dict[str, WindowUsage]:
    """RetrieveUserQuotaSummary 响应 → 窗口表。

    形状（2.43.1 实测）：response.groups[].buckets[]，bucket 含
    bucketId/window/remainingFraction/resetTime；对齐 metrik 解析的
    防御式写法（多键名候选、disabled 跳过）。双池（Gemini + 3p）按
    window 合并为一条主窗口 + subs 池分项（渲染层逐池画条，剩余列
    "剩余G%/3P%"）；两池 resetTime 可能不同，主窗口取最早到期；
    无 window 标记的 bucket 保持原名单条。
    """
    groups = ((data.get("response") or {}).get("groups")
              or data.get("groups") or [])
    pools: dict[str, list[tuple[str, WindowUsage]]] = {}
    singles: dict[str, WindowUsage] = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict) or bucket.get("disabled"):
                continue
            remaining = _bucket_remaining(bucket)
            if remaining is None:
                continue
            used = 100.0 - remaining
            status = "rate-limited" if remaining <= 0.0 else "ok"
            reset = _bucket_resets(bucket)
            window = _bucket_window(bucket)
            bid = _bucket_id(bucket)
            if window == bid:
                # 窗口名直接取自 bucketId 兜底（无 window 标记）：无主池
                # 语义，保持原名单条
                singles[window] = WindowUsage(
                    name=window, label=window, status=status,
                    used_percent=used, resets_at=reset)
                continue
            tag = bid.split("-", 1)[0] if "-" in bid else ""
            pools.setdefault(window, []).append((tag, WindowUsage(
                name=f"{tag}_{window}" if tag else window,
                label=_pool_label(tag, group), status=status,
                used_percent=used, resets_at=reset)))
    windows: dict[str, WindowUsage] = {}
    for window, entries in pools.items():
        entries.sort(key=lambda e: _POOL_ORDER.get(e[0], 99))
        subs = tuple(s for _, s in entries)
        # 两池重置线可能分叉（模型重置后实测 5h 差 3 小时、每周差 5 天）：
        # 主窗口倒计时取最早到期的池（按最紧的算），各池自身 reset 留在
        # subs 里供 TUI 逐池分列
        resets = [s.resets_at for s in subs if s.resets_at is not None]
        windows[window] = WindowUsage(
            name=window,
            label=WINDOW_LABELS.get(window, window),
            status=("rate-limited" if any(s.status == "rate-limited"
                                          for s in subs) else "ok"),
            used_percent=max(s.used_percent for s in subs),
            resets_at=min(resets) if resets else None,
            subs=subs)
    windows.update(singles)
    return windows


def _live_instances() -> list[tuple[str, int, str]]:
    """hub_*.json 按 mtime 新→旧出 (scheme, port, csrf)；同端口去重。

    csrf 只用于本地请求头，绝不打印/落盘。
    """
    out: list[tuple[str, int, str]] = []
    seen: set[int] = set()
    if not DAEMON_DIR.is_dir():
        return out
    try:
        paths = sorted(DAEMON_DIR.glob("hub_*.json"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return out
    for fp in paths:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        csrf = str(data.get("csrfToken") or "")
        for key, scheme in (("httpPort", "http"), ("httpsPort", "https")):
            port = data.get(key)
            if isinstance(port, int) and 0 < port < 65536 and port not in seen:
                seen.add(port)
                out.append((scheme, port, csrf))
    return out


_NOT_RUNNING = "Antigravity 未运行（打开桌面端后重试）"
# 实测（2027-01-01）：全局代理模式下持续 502，同一分钟内无凭据请求经
# 同一代理到同一端点却是 401（Google 正常应答）——拒绝发生在认证之后，
# 是 Google 额度后端按出口链路拒了带凭据的请求；规则模式分流到可用链
# 路即恢复，重开 LS 一般无效（连接池挂在旧节点上）。文案前置可行动项
# （小部件会截断到前 46 字）。
_BACKEND_FAIL = ("Antigravity 暂时取不到额度（切规则模式或换节点可恢复"
                 "——Google 按出口链路拒绝带凭据的额度请求，重开一般无效）")


async def fetch_quota() -> QuotaSnapshot:
    """本地 LS RPC 拉订阅额度。

    错误三分：没实例/全部连接失败 → 未运行；LS 在但回 5xx（它转发
    后端失败，如网络波动）→ 暂时取不到；200 但解析不出 → 响应异常。
    """
    now = datetime.now(timezone.utc)
    instances = _live_instances()
    if not instances:
        return QuotaSnapshot(windows={}, fetched_at=now, error=_NOT_RUNNING)
    saw_200 = False
    backend_failed = False
    async with httpx.AsyncClient(timeout=_TIMEOUT, verify=False) as client:
        for scheme, port, csrf in instances[:_MAX_INSTANCES]:
            try:
                resp = await client.post(
                    f"{scheme}://127.0.0.1:{port}{_RPC_PATH}",
                    headers={"X-Codeium-Csrf-Token": csrf,
                             "Content-Type": "application/json",
                             "Accept": "application/json"},
                    json={})
            except httpx.HTTPError:
                continue          # 连接失败（陈旧实例/未开）落下一个
            if resp.status_code >= 500:
                backend_failed = True   # LS 活着，但它连后端失败（501 同类）
                continue
            if resp.status_code != 200:
                continue          # 403 等本地拒绝，落下一个实例
            saw_200 = True
            try:
                data = resp.json()
            except ValueError:
                continue
            windows = _windows_from_quota_summary(data)
            if windows:
                return QuotaSnapshot(windows=windows, fetched_at=now)
    if saw_200:
        return QuotaSnapshot(windows={}, fetched_at=now,
                             error="Antigravity 额度响应无法解析")
    if backend_failed:
        return QuotaSnapshot(windows={}, fetched_at=now, error=_BACKEND_FAIL)
    return QuotaSnapshot(windows={}, fetched_at=now, error=_NOT_RUNNING)
