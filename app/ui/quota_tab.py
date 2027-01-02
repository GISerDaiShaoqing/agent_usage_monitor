"""额度页：窗口卡片（5小时 / 每周 / 每月）；无窗口套餐（本地部署）为统计卡。"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from rich.text import Text
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from .models_tab import human_tokens
from ..zen_client import QuotaSnapshot, WindowUsage, fmt_units, ordered_windows

BAR_WIDTH = 24

BLOCKS = "█▉▊▋▌▍▎▏"


def safe_widget_id(name: str) -> str:
    """窗口名 → Textual 合法控件 id（id 不允许冒号等字符，如 grant:glm-5.3）。"""
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", name)


def render_bar(percent: float, width: int = BAR_WIDTH) -> Text:
    """块字符进度条：percent 为已用 0-100。"""
    filled = max(0.0, min(100.0, percent)) / 100.0 * width
    full = int(filled)
    frac = filled - full
    bar = "█" * full
    if full < width and frac >= 0.5:
        bar += BLOCKS[3]  # ▌
        bar += " " * (width - full - 1)
    else:
        bar += " " * (width - full)
    return Text(bar)


def fmt_countdown(resets_at: datetime | None, now: datetime | None = None,
                  verb: str = "重置") -> str:
    if resets_at is None:
        return f"{verb}时间未知"
    now = now or datetime.now(timezone.utc)
    delta = resets_at - now
    if delta.total_seconds() <= 0:
        ago = int(-delta.total_seconds())
        days, rem = divmod(ago, 86400)
        hours, rem = divmod(rem, 3600)
        minutes = rem // 60
        if days > 0:
            return f"已{verb}（{days}天前）"
        if hours > 0:
            return f"已{verb}（{hours}小时前）"
        if minutes > 0:
            return f"已{verb}（{minutes}分钟前）"
        return f"刚刚{verb}"
    total = int(delta.total_seconds())
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        # 跨天也带分钟：整数截断下"2天0小时"能静止近一小时，看起来像
        # 卡住/不准；带上分钟即可见其在走（如"2天0小时17分后到期"）
        return f"{days}天{hours}小时{minutes}分后{verb}"
    if hours > 0:
        return f"{hours}小时{minutes}分后{verb}"
    return f"{minutes}分钟后{verb}"


def pool_color(s: WindowUsage) -> str:
    """多池分条/剩余分色的共用配色（与单池窗口行同语义，分叉的池红、
    偏紧黄、其余绿）。"""
    return ("red" if s.is_limited or s.is_low
            else "yellow" if s.remaining_percent <= 40 else "green")


class WindowCard(Static):
    """单个额度窗口卡片。"""

    def set_usage(self, usage: WindowUsage | None, plan_name: str = "") -> None:
        if usage is None:
            self.update(Text("暂无数据", style="dim"))
            return
        expired = (usage.resets_at is not None
                   and usage.resets_at <= datetime.now(timezone.utc))
        if expired:
            color, tag = "rgb(140,150,160)", ""
        elif usage.is_limited or usage.is_low:
            color, tag = "red", " ⚠"
        elif usage.remaining_percent <= 40:
            color, tag = "yellow", ""
        else:
            color, tag = "green", ""
        lines = Text()
        if usage.is_note_window:
            # 余额型窗口（DeepSeek 钱包）：金额直显，无 %"额度"语义
            lines.append(f"{usage.label}{tag}\n", style=f"bold {color}")
            lines.append(f"{usage.note}\n", style=f"bold {color}")
            lines.append("余额随消费即时变动", style="dim")
            self.update(lines)
            return
        lines.append(f"{usage.label} 额度{tag}\n", style=f"bold {color}")
        lines.append(render_bar(usage.used_percent))
        lines.append(f" {usage.used_percent:.0f}%\n", style=color)
        verb = "到期" if usage.name.startswith("grant") else "重置"
        # 多池窗口（Antigravity 双池）：主条为最差池，下行逐池分条（小条
        # + 已用%）；两池重置线分叉后（模型重置后实测不同时重置）逐池
        # 倒计时跟在各自分条后，不再单列主倒计时；相同时仍走单条免重复
        split_resets = (usage.subs is not None
                        and len({s.resets_at for s in usage.subs}) > 1)
        if usage.subs:
            for s in usage.subs:
                sc = pool_color(s)
                lines.append(f"{s.label} ", style="dim")
                lines.append(render_bar(s.used_percent))
                lines.append(f" {s.used_percent:.0f}%", style=sc)
                if split_resets:
                    lines.append(f" · {fmt_countdown(s.resets_at, verb=verb)}",
                                 style="dim")
                lines.append("\n")
        # "剩余"是两池共用前缀：只在两池状态一致时随该状态着色，混合
        # 状态保持中性弱化（单池窗口恒弱化）——与小部件同规则
        if usage.subs:
            pcs = [pool_color(s) for s in usage.subs]
            lab_style = f"bold {pcs[0]}" if len(set(pcs)) == 1 else "dim"
        else:
            lab_style = "dim"
        lines.append("剩余 ", style=lab_style)
        if usage.subs:
            # 与小部件同款逐池分色："剩余 72%/0%"（前池序 = subs 序，
            # Gemini 在前）
            for i, s in enumerate(usage.subs):
                if i:
                    lines.append("/", style="dim")
                lines.append(f"{s.remaining_percent:.0f}%",
                             style=f"bold {pool_color(s)}")
        else:
            lines.append(f"{usage.remaining_percent:.0f}%", style=f"bold {color}")
        if usage.units_remaining is not None:
            lines.append(f"（{fmt_units(usage.units_remaining)}）", style="dim")
        if usage.is_limited and split_resets:
            lines.append("  已限流", style="bold red")
        if not split_resets:
            lines.append("\n", style="default")
            lines.append(fmt_countdown(usage.resets_at, verb=verb), style="dim")
            if usage.is_limited:
                lines.append("  已限流", style="bold red")
        if plan_name:
            lines.append(f"\n{plan_name}", style="rgb(140,150,160)")
        self.update(lines)


class LocalStatsCard(Static):
    """本地部署页统计卡：无额度窗口，画累计 token / 调用次数 + Top5 模型
    条形（调用次数占比）。

    数据来自快照 stats（daiRH 账本 local 桶全时段累计，零网络）；与
    WindowCard 一样按套餐切换整卡重建，不跨页复用。
    """

    def set_stats(self, snap: QuotaSnapshot, plan_name: str = "") -> None:
        st = getattr(snap, "stats", None) or {}
        lines = Text()
        lines.append("本地部署 · 累计用量\n", style="bold")
        lines.append(f"{human_tokens(int(st.get('tokens') or 0))} tokens"
                     f" · {int(st.get('requests') or 0):,} 次调用\n",
                     style="cyan")
        top = [(str(m), int(n), int(t)) for m, n, t in (st.get("top") or [])]
        if top:
            max_req = max(n for _m, n, _t in top) or 1
            for model, n, _t in top[:5]:
                name = model if len(model) <= 22 else model[:21] + "…"
                lines.append(f"{name:<22}", style="dim")
                lines.append(render_bar(max(4.0, n / max_req * 100.0),
                                        BAR_WIDTH - 8))
                lines.append(f" {n:,} 次\n", style="cyan")
        else:
            lines.append("暂无本地调用记录（跑一次即有）\n", style="dim")
        if plan_name:
            lines.append(f"\n{plan_name}", style="rgb(140,150,160)")
        self.update(lines)


class QuotaTab(Vertical):
    def compose(self):
        self._cards: dict[str, WindowCard] = {}
        with Horizontal(id="quota-cards"):
            for name in ("rolling", "weekly", "monthly"):
                card = WindowCard(id=f"card-{name}")
                self._cards[name] = card
                yield card
        self._status = Static("", id="quota-status")
        yield self._status

    async def _rebuild_cards(self, names: list[str]) -> None:
        """按快照实际窗口重建卡片（如 ChatGPT Plus 只有 5 小时/每周）。"""
        container = self.query_one("#quota-cards")
        await container.remove_children()
        self._cards = {}
        cards = []
        for name in names:
            card = WindowCard(id=f"card-{safe_widget_id(name)}")
            self._cards[name] = card
            cards.append(card)
        if cards:
            await container.mount(*cards)

    async def _rebuild_local_card(self) -> None:
        """本地部署页：单张统计卡替换窗口卡片。"""
        container = self.query_one("#quota-cards")
        await container.remove_children()
        card = LocalStatsCard(id="card-local-stats")
        self._cards = {"local-stats": card}
        await container.mount(card)

    async def update_snapshot(self, snap: QuotaSnapshot, plan=None) -> None:
        plan_name = plan.name if plan is not None else ""
        stats = getattr(snap, "stats", None)
        if not snap.ok and (snap.error or not stats):
            if snap.error:
                err = Text(f"❌ {snap.error}", style="bold red")
                if plan_name:
                    err.append(f"（套餐: {plan_name}）", style="dim")
                self._status.update(err)
            else:
                # 无窗口且无统计：说明性信息，非报错
                note = getattr(snap, "note", "") or "该套餐没有额度窗口"
                info = Text(f"ℹ️ {note}", style="dim")
                if plan_name:
                    info.append(f"（套餐: {plan_name}）", style="dim")
                self._status.update(info)
            if "local-stats" in self._cards:
                # 从本地页切回窗口套餐：恢复三张默认卡片再置空
                await self._rebuild_cards(["rolling", "weekly", "monthly"])
            for card in self._cards.values():
                card.set_usage(None)
            return
        if snap.ok:
            names = [u.name for u in ordered_windows(snap.windows)]
            if names != list(self._cards):
                await self._rebuild_cards(names)
            for name, card in self._cards.items():
                card.set_usage(snap.windows.get(name), plan_name)
        else:
            # 本地部署页：无窗口有统计 → 单卡统计视图
            await self._rebuild_local_card()
            self._cards["local-stats"].set_stats(snap, plan_name)
        fetched_dt = snap.fetched_at.astimezone()
        if fetched_dt.date() == datetime.now().date():
            fetched = fetched_dt.strftime("%H:%M:%S")
        else:
            fetched = fetched_dt.strftime("%m-%d %H:%M")
        source = getattr(plan, "data_source", "") or "官方用量端点"
        tag = f" · 套餐: {plan_name}" if plan_name else ""
        stale = ""
        age = datetime.now(timezone.utc) - snap.fetched_at
        if age.total_seconds() > 900:
            stale = "，数据有延迟（对应客户端运行时自动更新）"
        extra = f" · {snap.note}" if getattr(snap, "note", "") else ""
        self._status.update(
            Text(f"✅ 更新于 {fetched}（数据源: {source}{tag}{stale}）{extra}",
                 style="dim"))
