"""订阅套餐抽象：每种 coding plan 一个 PlanDef。

额度拉取按 quota_type 分发；新套餐只需在 PLAN_DEFS 注册并实现对应
fetcher（app/zen_client.fetch_quota 为 zen-go 类型）即可接入。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

from . import config as cfg
from .antigravity_client import fetch_quota as fetch_antigravity_quota
from .deepseek_client import fetch_quota as fetch_deepseek_balance
from .readers.codex_reader import read_codex_rate_limits
from .workbuddy_client import fetch_quota as fetch_workbuddy_credits
from .zen_client import QuotaSnapshot, fetch_quota
from .zcode_client import fetch_quota as fetch_zcode_plan_quota


# ---- 额度拉取器注册表：quota_type -> fetcher(api_key) ----
QUOTA_FETCHERS: dict[str, Callable[[str], Awaitable[QuotaSnapshot]]] = {}


async def _fetch_zen_go(api_key: str) -> QuotaSnapshot:
    return await fetch_quota(api_key)


async def _fetch_deepseek_balance(api_key: str) -> QuotaSnapshot:
    # 参数签名对齐注册表；余额读 DSH 本地凭据，与 api_key 无关
    return await fetch_deepseek_balance()


async def _fetch_workbuddy_credits(api_key: str) -> QuotaSnapshot:
    # 参数签名对齐注册表；凭据走 config.json / 环境变量 / 客户端明文 auth，与 api_key 无关
    return await fetch_workbuddy_credits()


async def _fetch_antigravity(api_key: str) -> QuotaSnapshot:
    # 参数签名对齐注册表；本地语言服务器 RPC 与 api_key 无关
    return await fetch_antigravity_quota()


async def _fetch_chatgpt_plus(api_key: str) -> QuotaSnapshot:
    # 参数签名对齐注册表；实时线拉起本地 codex app-server（阻塞秒级，放
    # 线程跑避免卡 UI），失败自动回退 rollout 本地线；与 api_key 无关
    return await asyncio.to_thread(read_codex_rate_limits)


async def _fetch_local(api_key: str) -> QuotaSnapshot:
    # 本地部署不消耗订阅额度，无额度窗口；快照带本地调用统计（daiRH
    # 账本按 base_url 判定的 local 桶，全时段累计，零网络），渲染层
    # 据此画统计视图而非灰字说明。其它账本未来出现 local 行时在此并入
    def _collect() -> dict:
        from .readers.dairh_reader import read_dairh_usage
        rows = [r for r in read_dairh_usage().rows if r.provider == "local"]
        top = sorted(rows, key=lambda r: r.requests, reverse=True)[:5]
        return {"tokens": sum(r.processed for r in rows),
                "requests": sum(r.requests for r in rows),
                "top": [(r.model, r.requests, r.processed) for r in top]}

    stats = await asyncio.to_thread(_collect)
    return QuotaSnapshot(
        windows={}, fetched_at=datetime.now(timezone.utc),
        note="本地部署不消耗订阅额度，无额度窗口；分模型用量见模型页",
        stats=stats)


QUOTA_FETCHERS["zen-go"] = _fetch_zen_go
QUOTA_FETCHERS["antigravity"] = _fetch_antigravity
QUOTA_FETCHERS["local"] = _fetch_local
QUOTA_FETCHERS["zcode-start-plan"] = fetch_zcode_plan_quota
QUOTA_FETCHERS["deepseek-balance"] = _fetch_deepseek_balance
QUOTA_FETCHERS["workbuddy-credits"] = _fetch_workbuddy_credits
QUOTA_FETCHERS["chatgpt-plus"] = _fetch_chatgpt_plus


@dataclass
class PlanDef:
    id: str
    name: str
    quota_type: str                          # 额度接口类型
    provider_prefixes: tuple[str, ...] = ()  # 分模型统计的 provider 过滤（空=自动发现）
    note: str = ""                           # UI 提示（如未实现说明）
    data_source: str = ""                    # 额度页展示的数据源说明

    async def fetch_quota(self, api_key: str) -> QuotaSnapshot:
        fetcher = QUOTA_FETCHERS.get(self.quota_type)
        now = datetime.now(timezone.utc)
        if fetcher is None:
            return QuotaSnapshot(
                windows={}, fetched_at=now,
                error=f"「{self.name}」的额度接口暂未实现（预留扩展点："
                      f"quota_type=\"{self.quota_type}\"），可先在模型页看用量统计")
        return await fetcher(api_key)


# ---- 套餐注册表 ----
# 顺序即 s 键循环与设置页下拉顺序（额度页从上到下）。opencode-go /
# zcode-start-plan（智谱合并页）已实现；kimi 为预留槽位（接新订阅时注册
# 对应 fetcher 即可）
PLAN_DEFS: dict[str, PlanDef] = {
    "chatgpt-plus": PlanDef(
        id="chatgpt-plus",
        name="ChatGPT Plus",
        quota_type="chatgpt-plus",
        # Codex reader 优先按 rate_limits.plan_type=plus 将模型归入 openai；
        # ChatGPT Plus 页只显示这些 Plus 行及 OpenAI provider 行
        provider_prefixes=("openai",),
        note="实时线拉起本地 codex app-server（stdio JSON-RPC，Codex 自行"
             "向后端拉取，与扩展界面同源同值，凭据不经手）；失败回退"
             "~/.codex/sessions rollout（跑过会话才有数据）",
        data_source="本地 codex app-server 实时 / rollout rate_limits 兜底"
                    "（5 小时 + 每周窗口）",
    ),
    "antigravity": PlanDef(
        id="antigravity",
        name="Antigravity",
        quota_type="antigravity",
        # 会话 reader 未接入（conversations/*.db 的 protobuf 解析待单独立
        # 项）；先占位，models 页对本套餐暂空属预期
        provider_prefixes=("antigravity",),
        note="本地语言服务器 RPC 实时线（凭据由 LS 持有，零凭据经手）；"
             "需 Antigravity 桌面端在运行，未开时无数据源",
        data_source="本地 LS RetrieveUserQuotaSummary（Gemini + Claude/GPT"
                    " 双池，5 小时 + 每周）",
    ),
    "opencode-go": PlanDef(
        id="opencode-go",
        name="OpenCode Go",
        quota_type="zen-go",
        provider_prefixes=(),  # 空 = 自动发现（config.discover_provider_ids）
        data_source="opencode.ai 官方用量端点",
    ),
    "zcode-start-plan": PlanDef(
        id="zcode-start-plan",
        name="智谱 GLM",
        quota_type="zcode-start-plan",
        # 智谱三页合一（Start Plan + GLM Coding Plan + Z.ai Coding Plan）：
        # 额度页只用已接入的 Start Plan token 池，GLM/Z.ai Coding Plan 的
        # 模型行并入本页统计（前缀合并见 plan_provider_prefixes）；
        # 保留原 id 以延续 store 额度历史
        provider_prefixes=(),  # 空 = 动态发现 + coding-plan 前缀合并
        note="Start Plan 免费 token 池（GLM-5.3 / GLM-5.3-Flash），随 ZCode 桌面端"
             "本地日志刷新；GLM Coding Plan / Z.ai Coding Plan 额度接口待接入"
             "（模型页用量已并入本页追踪）",
        data_source="ZCode 桌面端本地日志",
    ),
    "deepseek-balance": PlanDef(
        id="deepseek-balance",
        name="DeepSeek 平台",
        quota_type="deepseek-balance",
        provider_prefixes=("deepseek-account",),
        note="DSH 登录过的账户余额（充值+赠币，按用付款）",
        data_source="platform.deepseek.com 账户端点（DSH 本地凭据）",
    ),
    "workbuddy-credits": PlanDef(
        id="workbuddy-credits",
        name="WorkBuddy（腾讯 CodeBuddy）",
        quota_type="workbuddy-credits",
        # 本地用量 reader（~/.workbuddy/projects JSONL）已接入：模型页统计
        # 装了客户端并跑过会话的机器上的分模型 token；前缀对齐 reader 的
        # 直连 provider（workbuddy/codebuddy）——经 magpie 网关路由的行
        # 已在 reader 内重归属到 opencode-go 等计费方，不落本套餐
        provider_prefixes=("workbuddy", "codebuddy"),
        note="免装客户端：扫码 refreshToken 主线 / Cookie 应急；模型页统计"
             "~/.workbuddy 本地转录（装了客户端才有）",
        data_source="www.workbuddy.cn 官方积分端点（summary + free/paid-packages）",
    ),
    "kimi-coding-plan": PlanDef(
        id="kimi-coding-plan",
        name="Kimi 会员",
        quota_type="kimi",
        provider_prefixes=("builtin:kimi",),
        note="额度接口待接入（预留扩展位）",
    ),
    "local": PlanDef(
        id="local",
        name="本地部署",
        quota_type="local",
        # 自建/非订阅端点桶（backend_route.LOCAL_PROVIDER）：daiRH 按
        # base_url 端点判定产出；DSH/其它账本未来出现同桶行自动并入
        provider_prefixes=("local",),
        note="自建/非订阅端点（实验室 vLLM/Ollama、本地 mock 等），"
             "不消耗任何订阅额度，无额度窗口；额度页/小部件显示累计用量统计",
        data_source="各 agent 本地账本中的非订阅端点调用"
                    "（模型页 provider 过滤 * 同批可见）",
    ),
}


def get_plan(plan_id: str) -> PlanDef:
    return PLAN_DEFS.get(plan_id) or PLAN_DEFS["opencode-go"]


def enabled_plans() -> list[PlanDef]:
    """按注册顺序返回全部套餐（未来可接 config 开关过滤）。"""
    return list(PLAN_DEFS.values())


def cycle_plan(current_id: str) -> PlanDef:
    """在注册表里循环切换。"""
    plans = enabled_plans()
    ids = [p.id for p in plans]
    try:
        return plans[(ids.index(current_id) + 1) % len(plans)]
    except ValueError:
        return plans[0]


def plan_provider_prefixes(plan_id: str) -> tuple[str, ...]:
    """分模型统计的 provider 过滤。opencode-go / 智谱合并页动态发现；其余用注册前缀。"""
    plan = get_plan(plan_id)
    if plan.id == "opencode-go":
        return cfg.discover_provider_ids()
    if plan.id == "zcode-start-plan":
        # 智谱合并页：Start Plan 免费池（动态发现，含 builtin:/account: 两形态）
        # + GLM/Z.ai Coding Plan 的行（未接入额度接口，但本地用量已可统计）。
        # 前缀收紧到 coding-plan 全名：宽的 bigmodel/zai 前缀会把 Start Plan
        # 免费池（如 account:bigmodel-start-plan）误捞进来
        base = cfg.discover_zcode_plan_providers()
        extra = ("builtin:bigmodel-coding-plan", "account:bigmodel-coding-plan",
                 "builtin:zai-coding-plan", "account:zai-coding-plan")
        return tuple(dict.fromkeys(base + extra))
    return plan.provider_prefixes
