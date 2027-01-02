"""模型页：分模型 token 统计表格 + 对比条 + 时间范围切换。

数据读取放常驻单 worker（single-flight，见 _collector），不在 UI 主线程
做耗时数据库操作。查询条件打包成不可变快照 _Query（范围/套餐/provider
过滤/since），定时刷新、初载与手动/切换请求统一经 refresh_data() 发布，
latest-request-wins：

- 定时刷新（main._ui_tick）：在途收集未完成时只是更新最新条件快照，
  绝不取消在途任务——旧版 exclusive worker 每个刷新周期重启一次，
  收集耗时 ≥ 轮询周期时被逐次取消，表格永远渲染不出来（_rows 恒空）。
- 切换范围/套餐/provider 过滤：语义条件变化即判切换，立即清空旧结果
  显示"统计中"；在途旧结果因快照不再等于最新条件在渲染前被丢弃，
  绝不顶着新标题渲染；在途任务结束后立即按最新快照补跑，不等下一轮
  定时刷新。快速连续切换经槽位覆盖自然合并，只处理最终状态。
- 读取异常：优先沿用同条件下上次成功结果并明确标注；无上次结果时
  显示读取失败（区分全部失败/部分失败）——绝不伪装成"没有用量数据"。
- "今天"口径 = 操作系统本地自然日零点（跟随本机时区，含 DST 边界），
  换算成 aware UTC 供各 reader 统一时间戳比较；7 天/30 天仍为滚动窗口。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from rich.text import Text
from textual.containers import Vertical
from textual.widgets import DataTable, Static

from ..pricing import Pricing
from ..readers.zcode_reader import (ModelUsageRow, UsageReport,
                                    merge_usage_rows)
from .. import config as cfg

TIME_RANGES = [("today", "今天 (1)"), ("7d", "7 天 (2)"),
               ("30d", "30 天 (3)"), ("all", "全部 (4)")]

BAR_WIDTH = 20
_LAST_OK_MAX = 8      # "上次成功结果"缓存上限（按语义条件键）


def human_tokens(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1e9:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1e6:.2f}M"
    if n >= 10_000:
        return f"{n / 1e3:.0f}k"
    return f"{n:,}"


def usd_str(cost: float | None) -> str:
    return f"${cost:.4f}" if cost is not None else "—"


def _system_midnight_utc(naive_mid: datetime) -> datetime:
    """系统本地墙钟零点 → aware UTC。

    不沿用"当前时刻"的固定偏移——datetime.now().astimezone() 只能给
    出当前的偏移，DST 边界日午夜的实际适用规则可能不同（如纽约春令
    日：当前 -4，午夜却是 -5）。墙钟交由操作系统时区规则解析
    （mktime，tm_isdst=-1 由规则判定），再取该时刻的 UTC。个别时区
    在午夜切换 DST 时，重叠/空缺零点由平台规则定解。
    """
    return datetime.fromtimestamp(time.mktime(naive_mid.timetuple()),
                                  tz=timezone.utc)


def local_day_start_utc(now: datetime | None = None) -> datetime:
    """本地自然日零点，换算成 aware UTC。

    now 缺省：系统本地时区的当前自然日——墙钟零点交由操作系统时区
    规则解析（_system_midnight_utc），DST 边界日午夜用该时刻的真实
    适用偏移；不硬编码任何时区。
    注入 now：按其自身时区定义"本地日"（测试用它模拟其它时区/DST，
    ZoneInfo 按 replace 后时刻的规则算偏移）；要求 aware datetime，
    内部比较统一 UTC 时间戳，不混 naive。
    """
    if now is None:
        return _system_midnight_utc(
            datetime.now().replace(hour=0, minute=0, second=0, microsecond=0))
    if now.tzinfo is None:
        raise ValueError("local_day_start_utc 需要 aware datetime（不混 naive）")
    return now.replace(hour=0, minute=0, second=0,
                       microsecond=0).astimezone(timezone.utc)


def _range_since(range_key: str) -> datetime | None:
    now = datetime.now(timezone.utc)
    return {
        "today": local_day_start_utc(),
        "7d": now - timedelta(days=7),
        "30d": now - timedelta(days=30),
        "all": None,
    }[range_key]


@dataclass(frozen=True)
class _Query:
    """一次统计的不可变查询条件快照（后台线程只读它，不碰 self._cfg）。"""
    range_key: str
    plan_id: str
    provider_filter: str
    since: datetime | None

    @property
    def key(self) -> tuple:
        # 语义条件：7d/30d 是滚动窗口（since 随请求时刻漂移，不参与身份
        # 判定，避免缓存随秒无限增长）；today 的语义含具体自然日——键里
        # 放当日零点的 UTC 时刻，跨午夜后即使没人切范围，下一次刷新也
        # 会识别为条件变化，昨日的缓存/在途结果一律不得跨日复用；
        # all 无时间维度。切换判定/过期丢弃/有效成功缓存都按这个键
        if self.range_key == "today":
            return ("today", self.plan_id, self.provider_filter, self.since)
        return (self.range_key, self.plan_id, self.provider_filter)


class ModelsTab(Vertical):
    def __init__(self, cfg_obj: cfg.Config, **kwargs):
        super().__init__(**kwargs)
        self._cfg = cfg_obj
        self._pricing = Pricing()
        self._range_key = "7d"
        self._rows: list[ModelUsageRow] = []
        self._warnings: list[str] = []
        self._shown_query: _Query | None = None   # 当前表格行对应的查询
        self._desired: _Query | None = None       # 最新请求的条件（latest-wins）
        self._reuse_note = ""                     # 非空 = 本表是同条件上次成功结果
        self._all_failed = False                  # 本轮全部数据源读取失败
        self._ever_shown = False                  # 是否出过任何结果（区分初载等待）
        self._last_ok: dict[tuple, tuple[_Query, list[ModelUsageRow],
                                         list[str]]] = {}
        self._wake = asyncio.Event()              # 发布请求 → 常驻收集循环
        self._collector_started = False

    def compose(self):
        self._header = Static("", id="models-header")
        yield self._header
        table = DataTable(id="models-table", cursor_type="row")
        table.add_columns("模型", "请求", "输入", "缓存读", "缓存写",
                          "输出", "推理", "合计", "对比条", "估算花费")
        yield table
        self._table = table
        self._footer = Static("", id="models-footer")
        yield self._footer

    def on_mount(self) -> None:
        self.refresh_data()
        self._ensure_collector()

    def set_range(self, key: str) -> None:
        if key in dict(TIME_RANGES):
            self._range_key = key
            self.refresh_data()

    def refresh_data(self) -> None:
        """发布一次统计请求（定时/初载/手动/切换共用，latest-request-wins）。

        不直接启动/取消任何任务：常驻收集循环空闲则立即取最新快照执行；
        在途则完成后立即按最新快照补跑（见 _collector）。
        """
        q = self._query_snapshot()
        if self._shown_query is None or self._shown_query.key != q.key:
            # 语义条件变化（初载或切换）：旧结果立即失效，清空表格进入
            # 等待态——旧范围/旧套餐数据绝不顶着新标题渲染
            self._rows, self._warnings = [], []
            self._reuse_note = ""
            self._shown_query = None
            self._render_waiting(q)
        self._desired = q
        self._wake.set()

    def _query_snapshot(self) -> _Query:
        return _Query(range_key=self._range_key,
                      plan_id=self._cfg.active_plan,
                      provider_filter=self._cfg.provider_filter,
                      since=_range_since(self._range_key))

    def _ensure_collector(self) -> None:
        if self._collector_started:
            return
        self._collector_started = True
        self.run_worker(self._collector(), group="models-load")

    async def _collector(self) -> None:
        """常驻收集循环（single-flight）：只此一个 worker，永不重启。

        完成一次收集后若语义条件已变（期间用户切换）或 wake 已置位
        （定时/手动请求），立即按最新快照补跑。不取消在途任务——
        asyncio.to_thread 的线程不会随协程取消立即停止，与其依赖取消
        语义，不如让旧结果靠快照比对在渲染前丢弃。
        """
        while True:
            try:
                await self._wake.wait()
            except asyncio.CancelledError:
                return                        # 应用退出/组件卸载
            self._wake.clear()
            q = self._desired
            if q is None:
                continue
            try:
                try:
                    rows, warnings, all_failed = await asyncio.to_thread(
                        self._collect_rows, q)
                except Exception as exc:      # 收集层崩溃 = 全部数据源读取失败
                    rows, warnings, all_failed = [], [str(exc)], True
                if q.key != self._desired.key:
                    continue                  # 期间已切换：过期结果渲染前丢弃
                self._apply_result(q, rows, warnings, all_failed)
            except asyncio.CancelledError:
                raise
            except Exception:
                continue                      # 渲染层异常也不许弄死常驻循环

    def _apply_result(self, q: _Query, rows: list[ModelUsageRow],
                      warnings: list[str], all_failed: bool) -> None:
        """落地一次未过期结果。

        缓存只收"干净"结果（无任何失败告警，含正常零用量）：零结果
        必须覆盖更早的非零缓存，失败时才能复用最近一次有效成功而不
        是跳过它恢复更早的统计；部分数据源失败的不完整结果照常展示
        但不入缓存（不得无条件覆盖之前可用的完整统计）。容量有界。
        """
        self._ever_shown = True
        self._reuse_note = ""
        self._all_failed = all_failed
        if not warnings and not all_failed:
            # 干净结果（含正常零用量）：入缓存并展示——零结果必须覆盖
            # 更早的非零缓存，失败时才复用最近一次有效成功
            self._last_ok[q.key] = (q, rows, warnings)
            if len(self._last_ok) > _LAST_OK_MAX:
                self._last_ok.pop(next(iter(self._last_ok)))
            self._rows, self._warnings = rows, warnings
        elif rows:
            # 部分失败仍有可用行：展示本轮新鲜数据（带告警），但不入
            # 缓存——不完整结果不得无条件覆盖之前可用的完整统计
            self._rows, self._warnings = rows, warnings
        elif warnings or all_failed:
            cached = self._last_ok.get(q.key)
            if cached is not None:
                # 同条件下最近一次有效成功仍在：沿用并如实标注。上次
                # 有效结果可能是零用量——此时明确"上次有效结果为零"，
                # 绝不伪装成本轮读取成功
                self._rows = cached[1]
                self._warnings = warnings
                self._reuse_note = ("本轮读取失败，显示同条件上次成功结果"
                                    if cached[1]
                                    else "上次有效结果为零用量")
            else:
                self._rows, self._warnings = [], warnings
        else:                       # 不可达（all_failed 蕴含 warnings），防御
            self._rows, self._warnings = [], []
        self._shown_query = q
        self._render_table(q)

    def _render_waiting(self, q: _Query) -> None:
        from .. import plans as plans_mod
        range_label = dict(TIME_RANGES)[q.range_key]
        self._header.update(Text(
            f"分模型 Token 统计 · 范围: {range_label} · 统计中…", style="bold"))
        self._table.clear()
        if self._ever_shown:
            plan_name = plans_mod.get_plan(q.plan_id).name
            note = f"条件已切换（{range_label} · {plan_name}），正在统计…"
        else:
            note = "正在统计…"
        self._footer.update(Text(note, style="dim"))

    def _since(self) -> datetime | None:
        # 兼容旧调用点的薄封装（内部统一走 _Query.since）
        return _range_since(self._range_key)

    def _collect_rows(
            self, q: _Query) -> tuple[list[ModelUsageRow], list[str], bool]:
        """在 worker 线程跑的数据收集（纯函数：只读 q，不改 UI 状态）。

        返回 (rows, warnings, all_failed)。all_failed = 本轮没有任何行
        且全部数据源都带失败告警（界面据此区分"全部失败"与
        "部分失败（其余该范围无用量）"）。
        """
        from ..readers.zcode_reader import read_zcode_usage
        from ..readers.opencode_reader import read_opencode_usage
        from ..readers.dairh_reader import read_dairh_usage
        from ..readers.codex_reader import read_codex_usage
        from ..readers.dsh_reader import read_dsh_usage
        from ..readers.workbuddy_reader import read_workbuddy_usage
        from ..readers.antigravity_reader import read_antigravity_usage
        from .. import plans as plans_mod

        since = q.since
        flt = q.provider_filter
        plan_id = q.plan_id
        if flt == "*":
            prefixes = None          # 全部 provider
        elif flt:
            prefixes = (flt,)        # 用户指定前缀
        else:
            prefixes = plans_mod.plan_provider_prefixes(plan_id)
        zr = read_zcode_usage(since=since, provider_prefixes=prefixes,
                              pricing=self._pricing)
        or_ = read_opencode_usage(since=since, pricing=self._pricing)
        if prefixes is not None:
            if flt:
                # 用户显式前缀：与其他数据源同一规则
                or_.rows = [r for r in or_.rows
                            if any(r.provider.startswith(p) for p in prefixes)]
            elif plan_id == "opencode-go":
                # opencode CLI 的调用都落 provider "opencode"（zen 网关），
                # 与 ZCode 侧 opencode-go-* 前缀不同名，按套餐语义放行
                or_.rows = [r for r in or_.rows
                            if r.provider.startswith("opencode")]
            else:
                # 其它套餐按各自前缀过滤，避免非当前套餐的模型混入统计
                or_.rows = [r for r in or_.rows
                            if any(r.provider.startswith(p) for p in prefixes)]

        # Codex rollout 的 rate_limits.plan_type=plus 按模型将调用归到
        # ChatGPT Plus（provider 改为 openai）；其余沿用 session_meta provider，
        # 缺字段的旧 rollout 仍归 opencode-go
        # daiRH（R 包直连网关）的本地账本：provider 缺省 opencode-go
        # （zen/go 网关），opencode-go 套餐下与 OpenCode 同源放行
        dr = read_dairh_usage(since=since, pricing=self._pricing)
        if prefixes is not None:
            if flt:
                dr.rows = [r for r in dr.rows
                           if any(r.provider.startswith(p) for p in prefixes)]
            elif plan_id == "opencode-go":
                # daiRH 是 zen/go 直连客户端，provider 缺省 opencode-go，
                # 与 OpenCode 同源放行（local 桶行不进 Go 页）
                dr.rows = [r for r in dr.rows
                           if r.provider.startswith("opencode")]
            else:
                # 其它套餐按各自前缀放行（如本地部署页收 local 桶行）
                dr.rows = [r for r in dr.rows
                           if any(r.provider.startswith(p) for p in prefixes)]

        cr = read_codex_usage(since=since, pricing=self._pricing)
        if flt:
            if prefixes is not None:
                cr.rows = [r for r in cr.rows
                           if any(r.provider.startswith(p) for p in prefixes)]
        elif plan_id == "opencode-go":
            cr.rows = [r for r in cr.rows
                       if r.provider.startswith("opencode")
                       or r.provider == "codex"]
        elif plan_id == "chatgpt-plus":
            cr.rows = [r for r in cr.rows
                       if r.provider.startswith("openai")]
        else:
            cr.rows = []
        # DSH（DeepSeek Harness）本地记录：provider 随 DSH 里的配置——
        # 默认 deepseek-account 只归 DeepSeek 平台套餐；配置成 zen/go
        # 网关的自定义 provider（opencode 开头）才归 opencode-go
        ds = read_dsh_usage(since=since)
        if prefixes is not None:
            if flt:
                ds.rows = [r for r in ds.rows
                           if any(r.provider.startswith(p) for p in prefixes)]
            elif plan_id == "opencode-go":
                ds.rows = [r for r in ds.rows
                           if r.provider.startswith("opencode")]
            else:
                ds.rows = [r for r in ds.rows
                           if any(r.provider.startswith(p) for p in prefixes)]
        # WorkBuddy/CodeBuddy 本地转录（~/.workbuddy/projects）：直连调用
        # provider 固定 workbuddy/codebuddy（积分计费，归 WorkBuddy 套餐）；
        # 经 magpie 路由的调用已在 reader 内按模型前缀重归属并剥前缀
        # （opencode-go/deepseek-account/openai/workbuddy），统一按当前
        # 套餐前缀放行——与其它数据源同一规则
        wb = read_workbuddy_usage(since=since, pricing=self._pricing)
        if prefixes is not None:
            wb.rows = [r for r in wb.rows
                       if any(r.provider.startswith(p) for p in prefixes)]
        # Antigravity 本地会话库（~/.gemini/antigravity/conversations）：
        # 额度线走 LS RPC，分模型 token 出本地账本；provider 固定
        # antigravity，只归 Antigravity 套餐
        ar = read_antigravity_usage(since=since)
        if prefixes is not None:
            ar.rows = [r for r in ar.rows
                       if any(r.provider.startswith(p) for p in prefixes)]
        all_reports = [zr, or_, dr, cr, ds, wb, ar]
        rows = self._merge(*(rep for rep in all_reports if rep.rows))
        warnings = zr.warnings + or_.warnings
        if flt or plan_id == "opencode-go" or dr.rows or cr.rows \
                or ds.rows or plan_id == "chatgpt-plus":
            warnings += dr.warnings + cr.warnings + ds.warnings
        if plan_id == "workbuddy-credits" or wb.rows:
            warnings += wb.warnings
        if plan_id == "antigravity" or ar.rows:
            warnings += ar.warnings
        failed = [rep for rep in all_reports if rep.warnings]
        all_failed = not rows and len(failed) == len(all_reports)
        return rows, warnings, all_failed

    def _merge(self, *reports: UsageReport) -> list[ModelUsageRow]:
        # source 入键：同名模型跨数据源（如 glm-5.3-flash 同名出现
        # 在 ZCode / daiRH）不吞行，各自带后缀展示；同源内不同
        # provider（直连 vs magpie 网关路由）是同一调用方同一计费方，
        # 合并为一行（见 merge_usage_rows）
        return merge_usage_rows(
            [row for rep in reports for row in rep.rows])

    def _render_table(self, q: _Query) -> None:
        range_label = dict(TIME_RANGES)[q.range_key]
        total_req = sum(r.requests for r in self._rows)
        self._header.update(Text(
            f"分模型 Token 统计 · 范围: {range_label} · 共 {total_req} 次请求",
            style="bold"))

        table = self._table
        table.clear()
        max_processed = max((r.processed for r in self._rows), default=0) or 1
        for r in self._rows[:50]:
            cost = self._pricing.cost(
                r.model, input_uncached=r.input_uncached, output=r.output,
                cache_read=r.cache_read, cache_write=r.cache_write)
            bar_len = int(r.processed / max_processed * BAR_WIDTH)
            bar = Text("█" * bar_len + "░" * (BAR_WIDTH - bar_len))
            bar.style = "cyan"
            model_text = Text(r.model)
            # 每行都标注数据源后缀：三个本地数据源平等，同名模型
            # （如 glm-5.3-flash）跨源出现时一眼可分
            suffix = {"": " ·zcode", "codex": " ·codex",
                      "opencode": " ·opencode", "dairh": " ·daiRH",
                      "dsh": " ·dsh", "workbuddy": " ·workbuddy",
                      "antigravity": " ·antigravity",
                      }.get(r.source, "")
            if suffix:
                model_text.append(suffix, style="dim")
            if r.errors:
                model_text.append(f" ({r.errors} err)", style="red")
            table.add_row(
                model_text,
                Text(str(r.requests), justify="right"),
                Text(human_tokens(r.input_uncached), justify="right"),
                Text(human_tokens(r.cache_read), justify="right", style="dim"),
                Text(human_tokens(r.cache_write), justify="right", style="dim"),
                Text(human_tokens(r.output), justify="right"),
                Text(human_tokens(r.reasoning), justify="right", style="dim"),
                Text(human_tokens(r.processed), justify="right", style="bold"),
                bar,
                usd_str(cost),
            )

        if not self._rows:
            if self._warnings:
                # 读取失败绝不伪装成"没有用量数据"；区分全部失败与部分失败
                lead = ("读取失败" if self._all_failed
                        else "部分数据源读取失败（其余该范围无用量）")
                text = lead + "：" + "；".join(self._warnings[:2])
                if self._reuse_note:
                    # 上次有效结果为零用量时如实标注
                    text += " · " + self._reuse_note
                self._footer.update(Text(text, style="bold red"))
            else:
                self._footer.update(Text(
                    "该时间范围内没有用量数据", style="dim"))
            return
        table.display = True
        total_cost = 0.0
        unpriced = False
        for r in self._rows:
            c = self._pricing.cost(
                r.model, input_uncached=r.input_uncached, output=r.output,
                cache_read=r.cache_read, cache_write=r.cache_write)
            if c is None:
                unpriced = True
            else:
                total_cost += c
        note = f"估算总花费 ${total_cost:.4f}"
        if unpriced:
            note += "（部分模型无单价，未计入）"
        if self._reuse_note:
            note = self._reuse_note + " · " + note
        if self._warnings:
            note += " · " + "；".join(self._warnings[:2])
        self._footer.update(Text(note, style="dim"))
