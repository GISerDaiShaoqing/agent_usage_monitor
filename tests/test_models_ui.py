"""T16–T25：ModelsTab 界面级回归（Textual 无头真 UI，run_test 驱动）。

界面测试把 _collect_rows 类级补丁为可编排假账本（行内容把"范围|套餐"
编码进模型名），绝不读真实用户数据库；App 挂载前即屏蔽额度轮询与
快照写库（app._poll_and_store → no-op），挂载后屏蔽历史读取；定时
prune 周期 120s 远超测试时长不会触发。T22/T23 为纯函数注入测试
（无 UI、无数据库）。

运行：python tests/test_models_ui.py
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app.ui.models_tab as mt
from app.main import OCGoQuotaApp
from app.readers.zcode_reader import ModelUsageRow


def _row(tag: str, req: int = 5) -> ModelUsageRow:
    return ModelUsageRow(model=tag, provider="antigravity",
                         source="antigravity", requests=req,
                         input_uncached=100 * req, output=10 * req)


def _static_text(w) -> str:
    return str(w.render())


class FakeCollector:
    """可编排的假 _collect_rows：按语义键路由行/告警/异常/延迟/闸门。

    bind() 用普通函数做类级补丁（run_test 挂载前生效，保证首次收集
    即走假账本）；行内容把语义键编码进模型名（m-{范围}|{套餐}），
    断言"哪份结果渲染在哪个标题下"。max_concurrent 钉死 single-flight。
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.gates: dict[tuple, threading.Event] = {}
        self.errors: dict[tuple, Exception] = {}
        self.slow: dict[tuple, float] = {}
        self.zero: set[tuple] = set()
        self.rows: dict[tuple, list] = {}      # 按 key 定制返回行
        self.warn: dict[tuple, tuple[list, bool]] = {}   # 按 key 定制告警
        self.calls: list[tuple] = []
        self.max_concurrent = 0
        self._cur = 0
        self._orig = None

    def bind(self) -> None:
        fc = self
        self._orig = mt.ModelsTab._collect_rows

        def fake(tab, q: mt._Query):
            return fc._run(q)

        mt.ModelsTab._collect_rows = fake

    def restore(self) -> None:
        mt.ModelsTab._collect_rows = self._orig

    def gate(self, key: tuple) -> threading.Event:
        ev = threading.Event()
        self.gates[key] = ev
        return ev

    def _run(self, q: mt._Query):
        key = q.key
        with self.lock:
            self.calls.append(key)
            self._cur += 1
            self.max_concurrent = max(self.max_concurrent, self._cur)
        try:
            ev = self.gates.get(key)
            if ev is not None and not ev.wait(timeout=15):
                raise RuntimeError("gate timeout")
            delay = self.slow.get(key)
            if delay:
                time.sleep(delay)
            err = self.errors.get(key)
            if err is not None:
                raise err
            if key in self.rows:
                rows = list(self.rows[key])
            elif key in self.zero:
                rows = []
            else:
                tag = f"m-{key[0]}|{key[1]}"
                if len(key) > 3 and key[3] is not None:
                    # today 键带自然日零点：行标记带日期以区分跨午夜
                    tag += f"|{key[3].astimezone(timezone.utc).date()}"
                rows = [_row(tag)]
            if key in self.warn:
                warns, all_failed = self.warn[key]
                return rows, list(warns), all_failed
            return rows, [], False
        finally:
            with self.lock:
                self._cur -= 1


class RenderSpy:
    """记录每次 _render_table 落地时的（范围标签, 模型名列表）。"""

    def __init__(self):
        self.records: list[tuple[str, list[str]]] = []
        self._orig = None

    def bind(self) -> None:
        spy = self
        self._orig = mt.ModelsTab._render_table

        def wrapper(tab, q: mt._Query):
            spy.records.append(
                (dict(mt.TIME_RANGES)[q.range_key],
                 [r.model for r in tab._rows]))
            spy._orig(tab, q)

        mt.ModelsTab._render_table = wrapper

    def restore(self) -> None:
        mt.ModelsTab._render_table = self._orig


async def _noop_history() -> None:
    pass


def make_app(interval: float = 3600.0) -> OCGoQuotaApp:
    """建 App：关定时刷新（除非测试显式要小周期）、屏蔽额度轮询。

    不调用 cfg.save()——只改内存中的 refresh_interval/active_plan，
    绝不写用户配置文件。
    """
    app = OCGoQuotaApp()
    app.cfg.refresh_interval = interval
    app._poll_and_store = lambda: None
    return app


async def _wait_until(pred, pilot, timeout: float = 8.0,
                      step: float = 0.05) -> bool:
    waited = 0.0
    while waited < timeout:
        await pilot.pause(step)
        waited += step
        if pred():
            return True
    return False


async def t16_slow_collect_survives_ticks():
    """统计耗时 > 两倍定时刷新间隔：最终仍正常渲染（并发恒为 1）。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app(interval=0.05)          # 收集 0.4s ≫ 两倍周期 0.1s
        fc.slow[("7d", app.cfg.active_plan, "")] = 0.4
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            plan = app.cfg.active_plan
            ok = await _wait_until(lambda: bool(tab._rows), pilot, timeout=6)
            assert ok, "慢收集跨多个定时周期后未渲染"
            assert tab._rows[0].model == f"m-7d|{plan}"
            assert fc.max_concurrent == 1, f"并发超 1：{fc.max_concurrent}"
    finally:
        fc.restore()
        spy.restore()


async def t17_switch_range_discards_stale():
    """7 天收集进行中切到今天：旧 7 天结果不得以"今天"标题渲染。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        plan = app.cfg.active_plan
        key7 = ("7d", plan, "")
        gate = fc.gate(key7)                   # 挂载前布闸：首次收集即被卡住
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            await pilot.pause(0.5)             # 7 天收集起飞并被闸门卡住
            assert key7 in fc.calls, "7 天收集未起飞"
            n0 = len(spy.records)
            tab.set_range("today")             # 用户切换 → 旧结果立即失效
            await pilot.pause(0.1)
            assert "今天" in _static_text(tab._header)
            assert tab._rows == [], "切换后旧 7 天结果未清空"
            assert "统计" in _static_text(tab._footer)
            gate.set()                         # 旧任务完成 → 必须被丢弃
            ok = await _wait_until(
                lambda: bool(tab._rows)
                and tab._rows[0].model.startswith(f"m-today|{plan}"),
                pilot, timeout=5)
            assert ok, "切换后未按新条件补跑渲染"
            assert "今天" in _static_text(tab._header)
            # 切换点之后任何落地渲染都不得带旧 7 天数据
            for _, models in spy.records[n0:]:
                assert all(not m.startswith("m-7d|") for m in models), \
                    f"旧 7 天结果被渲染：{models}"
    finally:
        fc.restore()
        spy.restore()


async def t18_switch_plan_discards_stale():
    """Antigravity 统计进行中切到另一套餐：旧套餐结果不得覆盖新页。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        plan = app.cfg.active_plan
        target = ("chatgpt-plus" if plan != "chatgpt-plus"
                  else "opencode-go")
        key7 = ("7d", plan, "")
        gate = fc.gate(key7)                   # 挂载前布闸：首次收集即被卡住
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            await pilot.pause(0.5)
            assert key7 in fc.calls
            n0 = len(spy.records)
            app.cfg.active_plan = target       # 与套餐切换处理器同径（不 save）
            await app._ui_tick()
            await pilot.pause(0.1)
            assert tab._rows == [], "切换套餐后旧套餐结果未清空"
            gate.set()                         # 旧套餐任务完成 → 必须被丢弃
            ok = await _wait_until(
                lambda: bool(tab._rows)
                and tab._rows[0].model == f"m-7d|{target}", pilot, timeout=5)
            assert ok, "切换套餐后未按新套餐补跑渲染"
            for _, models in spy.records[n0:]:
                assert all(not m.endswith(f"|{plan}") for m in models), \
                    f"旧套餐结果渲染进新套餐页：{models}"
    finally:
        fc.restore()
        spy.restore()


async def t19_rapid_switches_coalesce():
    """快速连切 7 天→今天→30 天→全部：只处理最终态，后台任务受控。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        fc.slow[("7d", app.cfg.active_plan, "")] = 0.25   # 拉长首个收集制造重叠窗口
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            plan = app.cfg.active_plan
            n0 = len(spy.records)
            tab.set_range("today")
            tab.set_range("7d")
            tab.set_range("30d")
            tab.set_range("all")               # 无 pause 连切：槽位覆盖合并
            ok = await _wait_until(
                lambda: bool(tab._rows)
                and tab._rows[0].model == f"m-all|{plan}", pilot, timeout=6)
            assert ok, "快速切换后未渲染最终条件的结果"
            assert "全部" in _static_text(tab._header)
            starts = [k[0] for k in fc.calls]
            assert "today" not in starts and "30d" not in starts, \
                f"中间切换未被合并：{starts}"
            assert fc.max_concurrent == 1, f"并发超 1：{fc.max_concurrent}"
            for _, models in spy.records[n0:]:
                assert all(m.startswith("m-all|") for m in models), \
                    f"中间条件结果被渲染：{models}"
    finally:
        fc.restore()
        spy.restore()


async def t20_failure_keeps_last_ok_and_marks():
    """失败：同条件沿用上次成功并标注；无缓存则明确显示读取失败。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            plan = app.cfg.active_plan
            key7 = ("7d", plan, "")
            ok = await _wait_until(lambda: bool(tab._rows), pilot, timeout=5)
            assert ok
            baseline = [r.model for r in tab._rows]
            assert "读取失败" not in _static_text(tab._footer)
            # 同条件复刷失败：沿用上次成功结果，不闪空表、不伪装零用量
            fc.errors[key7] = RuntimeError("simulated error")
            tab.refresh_data()
            ok = await _wait_until(
                lambda: "读取失败" in _static_text(tab._footer), pilot, 5)
            assert ok, "复刷失败未标注"
            assert "本轮读取失败，显示同条件上次成功结果" \
                in _static_text(tab._footer)
            assert [r.model for r in tab._rows] == baseline, "上次成功结果丢失"
            assert "该时间范围内没有用量数据" not in _static_text(tab._footer)
            # 换范围失败且无缓存：明确显示读取失败，绝不显示零用量文案
            fc.errors.pop(key7)
            key30 = ("30d", plan, "")
            fc.errors[key30] = RuntimeError("simulated error 2")
            tab.set_range("30d")
            ok = await _wait_until(
                lambda: "读取失败" in _static_text(tab._footer), pilot, 5)
            assert ok
            text = _static_text(tab._footer)
            assert "该时间范围内没有用量数据" not in text
            assert tab._rows == []
    finally:
        fc.restore()
        spy.restore()


async def t21_recovery_after_failure():
    """统计任务抛异常后恢复：下一次刷新正常出数（常驻循环未死）。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            plan = app.cfg.active_plan
            key30 = ("30d", plan, "")
            fc.errors[key30] = RuntimeError("boom")
            tab.set_range("30d")
            ok = await _wait_until(
                lambda: "读取失败" in _static_text(tab._footer), pilot, 5)
            assert ok, "异常未显示为读取失败"
            assert tab._rows == []
            fc.errors.pop(key30)               # 后台故障恢复
            tab.refresh_data()
            ok = await _wait_until(lambda: bool(tab._rows), pilot, timeout=5)
            assert ok, "异常恢复后无法继续刷新"
            assert tab._rows[0].model == f"m-30d|{plan}"
    finally:
        fc.restore()
        spy.restore()


def t22_today_local_day_boundaries():
    """UTC+8 的跨日边界与系统时区自洽："今天"=本地自然日零点。"""
    tz8 = timezone(timedelta(hours=8))
    n = datetime(2027, 1, 1, 23, 27, 41, tzinfo=tz8)
    s = local(n)
    assert s == datetime(2027, 1, 1, tzinfo=tz8), f"起点错误：{s}"
    assert s.astimezone(timezone.utc) == datetime(
        2026, 12, 31, 16, tzinfo=timezone.utc)
    assert local(datetime(2027, 1, 2, 0, 0, 1, tzinfo=tz8)) == \
        datetime(2027, 1, 2, tzinfo=tz8)           # 00:00:01 归新的一天
    assert local(datetime(2027, 1, 1, 23, 59, 59, 999999, tzinfo=tz8)) == \
        datetime(2027, 1, 1, tzinfo=tz8)           # 23:59:59 仍属当天
    # 真实系统时区：起点换回本地必为今日零点（复核报告的场景）
    loc = local(datetime.now().astimezone()).astimezone()
    assert (loc.hour, loc.minute, loc.second) == (0, 0, 0), \
        f"系统时区起点非本地零点：{loc}"
    # 阅读方向复核：本地 23:27 时旧实现（UTC 零点）会落到 08:00 本地，
    # 新实现起点必须早于它 8 小时
    assert local(n) < n.replace(hour=8, minute=0, second=0, microsecond=0)


def local(now: datetime) -> datetime:
    return mt.local_day_start_utc(now)


def t23_other_timezones_dst():
    """其它时区/夏令时边界（zoneinfo 真实规则）与 naive 拒绝。"""
    ny = ZoneInfo("America/New_York")
    utc = timezone.utc
    # 春令日：跳变前 01:30 EST(-5) 与跳变后 03:30 EDT(-4) 同属一个自然日
    assert local(datetime(2026, 3, 8, 1, 30, tzinfo=ny)) == \
        datetime(2026, 3, 8, 5, tzinfo=utc)
    assert local(datetime(2026, 3, 8, 3, 30, tzinfo=ny)) == \
        datetime(2026, 3, 8, 5, tzinfo=utc)
    # 秋令日：01:30 有两次（fold 0/1），零点 00:00 只出现一次（EDT -4）
    assert local(datetime(2026, 11, 1, 1, 30, fold=0, tzinfo=ny)) == \
        datetime(2026, 11, 1, 4, tzinfo=utc)
    # 其它时区（上海无 DST）与 UTC 时区本身
    sh = ZoneInfo("Asia/Shanghai")
    assert local(datetime(2027, 1, 1, 23, 27, 41, tzinfo=sh)) == \
        datetime(2027, 1, 1, tzinfo=sh)
    assert local(datetime(2027, 1, 1, 15, tzinfo=utc)) == \
        datetime(2027, 1, 1, tzinfo=utc)
    # 不混 naive：naive 输入必须被拒绝
    try:
        local(datetime(2027, 1, 1))
        raise AssertionError("naive datetime 未被拒绝")
    except ValueError:
        pass


async def t24_zero_vs_failure_distinct():
    """正常零用量与读取失败的界面表现必须不同。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        plan = app.cfg.active_plan
        key7 = ("7d", plan, "")
        fc.zero.add(key7)                      # 挂载前布零：首收集即零用量
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            ok = await _wait_until(
                lambda: "没有用量数据" in _static_text(tab._footer), pilot, 5)
            assert ok, "零用量未显示"
            assert "读取失败" not in _static_text(tab._footer)
            fc.zero.discard(key7)
            fc.errors[key7] = RuntimeError("simulated error")
            tab.refresh_data()
            ok = await _wait_until(
                lambda: "读取失败" in _static_text(tab._footer), pilot, 5)
            assert ok, "读取失败未显示"
            text = _static_text(tab._footer)
            assert "没有用量数据" not in text, "读取失败伪装成了零用量"
    finally:
        fc.restore()
        spy.restore()


async def t25_pending_runs_immediately_without_tick():
    """切换条件后不等下一轮定时刷新：在途任务一结束立即补跑最新查询。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app(interval=3600)          # 定时刷新完全不参与
        plan = app.cfg.active_plan
        key7 = ("7d", plan, "")
        gate = fc.gate(key7)                   # 挂载前布闸：首次收集即被卡住
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            await pilot.pause(0.5)
            assert key7 in fc.calls, "7 天收集未起飞"
            tab.set_range("today")             # 切换 → 旧结果失效，等待补跑
            await pilot.pause(0.1)
            assert tab._rows == []
            gate.set()                         # 旧任务结束 → 应立即补跑（无 tick）
            ok = await _wait_until(
                lambda: bool(tab._rows)
                and tab._rows[0].model.startswith(f"m-today|{plan}"),
                pilot, timeout=3)
            assert ok, "在途任务结束后未立即补跑最新查询"
            assert "今天" in _static_text(tab._header)
            assert fc.max_concurrent == 1
    finally:
        fc.restore()
        spy.restore()


async def t26_today_cache_not_reused_across_midnight():
    """昨日 today 成功 → 跨午夜 → 首次读取失败：不得复用昨日数据。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        plan = app.cfg.active_plan
        real_fn = mt.local_day_start_utc
        day1 = real_fn()
        day2 = day1 + timedelta(days=1)
        key1 = ("today", plan, "", day1)
        key2 = ("today", plan, "", day2)
        mt.local_day_start_utc = lambda now=None: day1    # "昨日"
        try:
            async with app.run_test(size=(120, 40)) as pilot:
                app._history_tab.refresh_data = _noop_history
                tab = app._models_tab
                tab.set_range("today")         # 挂载默认 7d，today 需显式切换
                ok = await _wait_until(
                    lambda: any(r.model.startswith("m-today|")
                                for r in tab._rows), pilot, 5)
                assert ok, "昨日 today 未渲染"
                assert key1 in tab._last_ok
                fc.errors[key2] = RuntimeError("midnight failure")
                mt.local_day_start_utc = lambda now=None: day2   # 跨午夜
                tab.refresh_data()               # 定时刷新路径即可识别
                ok = await _wait_until(
                    lambda: "读取失败" in _static_text(tab._footer), pilot, 5)
                assert ok, "跨午夜后的失败未显示"
                assert tab._rows == [], "跨午夜后复用了昨天的 today 数据"
                assert "该时间范围内没有用量数据" not in _static_text(tab._footer)
        finally:
            mt.local_day_start_utc = real_fn
    finally:
        fc.restore()
        spy.restore()


async def t27_premidnight_slow_task_discarded():
    """午夜前启动的慢 today 查询在午夜后完成：不得覆盖新一天统计。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        plan = app.cfg.active_plan
        real_fn = mt.local_day_start_utc
        day1 = real_fn()
        day2 = day1 + timedelta(days=1)
        key1 = ("today", plan, "", day1)
        gate = fc.gate(key1)
        mt.local_day_start_utc = lambda now=None: day1
        try:
            async with app.run_test(size=(120, 40)) as pilot:
                app._history_tab.refresh_data = _noop_history
                tab = app._models_tab
                tab.set_range("today")         # 挂载默认 7d，today 需显式切换
                ok = await _wait_until(lambda: key1 in fc.calls, pilot, 3)
                assert ok, "午夜前 today 收集未起飞"
                n0 = len(spy.records)
                mt.local_day_start_utc = lambda now=None: day2   # 跨午夜
                tab.refresh_data()
                await pilot.pause(0.1)
                assert "统计" in _static_text(tab._footer)
                gate.set()                       # 午夜后旧任务才完成
                ok = await _wait_until(
                    lambda: bool(tab._rows)
                    and f"|{day2.astimezone(timezone.utc).date()}"
                        in tab._rows[0].model, pilot, timeout=5)
                assert ok, "跨午夜后未按新一天补跑渲染"
                # 切换点之后落地渲染不得带昨日（午夜前）的数据
                for _, models in spy.records[n0:]:
                    assert all(
                        f"|{day1.astimezone(timezone.utc).date()}"
                        not in m for m in models), \
                        f"午夜前启动的旧结果覆盖了新一天统计：{models}"
        finally:
            mt.local_day_start_utc = real_fn
    finally:
        fc.restore()
        spy.restore()


async def t28_zero_overrides_nonzero_cache():
    """先 8 次 → 正常归零 → 失败：复用零结果，不恢复更早的 8 次。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        plan = app.cfg.active_plan
        key7 = ("7d", plan, "")
        fc.rows[key7] = [_row("m-eight", req=8)]
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            ok = await _wait_until(
                lambda: any(r.model == "m-eight" for r in tab._rows), pilot, 5)
            assert ok, "初始 8 次未渲染"
            fc.rows.pop(key7)                  # 先撤行定制，zero 分支才生效
            fc.zero.add(key7)                  # 正常读取归零（干净结果）
            tab.refresh_data()
            ok = await _wait_until(
                lambda: "没有用量数据" in _static_text(tab._footer), pilot, 5)
            assert ok, "正常零用量未显示"
            fc.zero.discard(key7)
            fc.errors[key7] = RuntimeError("simulated error")
            tab.refresh_data()
            ok = await _wait_until(
                lambda: "读取失败" in _static_text(tab._footer), pilot, 5)
            assert ok
            assert tab._rows == [], "失败后恢复了更早的非零统计"
            assert "上次有效结果为零用量" in _static_text(tab._footer), \
                "零缓存复用未如实标注"
            assert "该时间范围内没有用量数据" not in _static_text(tab._footer)
    finally:
        fc.restore()
        spy.restore()


async def t29_rolling_window_expired_data_not_reshown():
    """7d/30d 滚动窗口数据过期归零后，失败不得重现已过期数据。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        plan = app.cfg.active_plan
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            for rk in ("7d", "30d"):
                key = (rk, plan, "")
                tag = f"m-{rk}-expired"
                fc.rows[key] = [_row(tag, req=6)]
                tab.set_range(rk)
                ok = await _wait_until(
                    lambda t=tag: any(r.model == t for r in tab._rows),
                    pilot, 5)
                assert ok, f"{rk} 过期数据未先渲染"
                fc.rows.pop(key)               # 先撤行定制，zero 分支才生效
                fc.zero.add(key)               # 数据滑出窗口：正常归零
                tab.refresh_data()
                ok = await _wait_until(
                    lambda: "没有用量数据" in _static_text(tab._footer),
                    pilot, 5)
                assert ok, f"{rk} 过期归零未生效"
                fc.zero.discard(key)
                fc.errors[key] = RuntimeError("stale")
                tab.refresh_data()
                ok = await _wait_until(
                    lambda: "读取失败" in _static_text(tab._footer), pilot, 5)
                assert ok
                assert not any(r.model == tag for r in tab._rows), \
                    f"{rk} 失败后重现已过期数据"
                assert "上次有效结果为零用量" in _static_text(tab._footer)
                fc.errors.pop(key)
    finally:
        fc.restore()
        spy.restore()


def t30_default_path_dst():
    """默认生产路径（now=None）的 DST 边界：不沿用当前固定偏移。

    宿主（UTC+8）无 DST 且无法改进程时区——用 ZoneInfo 真实规则
    替换 OS 规则边界（mktime），模拟"OS 给纽约墙钟"的默认获取路径。
    """
    real_dt = mt.datetime
    real_mktime = mt.time.mktime
    ny = ZoneInfo("America/New_York")
    wall = [datetime(2026, 3, 8, 3, 30)]       # naive 纽约墙钟

    class _FakeDT:
        now = staticmethod(lambda: wall[0])
        fromtimestamp = staticmethod(datetime.fromtimestamp)

    def ny_mktime(tt):
        return datetime(*tt[:6]).replace(tzinfo=ny).timestamp()

    mt.datetime = _FakeDT
    mt.time.mktime = ny_mktime
    try:
        s = mt.local_day_start_utc()           # 春令日（墙钟已跳变到 EDT）
        assert s == datetime(2026, 3, 8, 5, tzinfo=timezone.utc), \
            f"春令日午夜错误：{s}"
        # 旧实现（沿用当前固定偏移 -4）会得 04:00Z——修复后必须不同
        assert s != datetime(2026, 3, 8, 4, tzinfo=timezone.utc)
        wall[0] = datetime(2026, 11, 1, 1, 30)  # 秋令日（回拨后墙钟）
        s = mt.local_day_start_utc()
        assert s == datetime(2026, 11, 1, 4, tzinfo=timezone.utc), \
            f"秋令日午夜错误：{s}"
        # 旧实现（沿用当前固定偏移 -5）会得 05:00Z——修复后必须不同
        assert s != datetime(2026, 11, 1, 5, tzinfo=timezone.utc)
    finally:
        mt.datetime = real_dt
        mt.time.mktime = real_mktime
    # 未打补丁的默认路径在宿主（UTC+8）上仍正确
    loc = mt.local_day_start_utc().astimezone()
    assert (loc.hour, loc.minute, loc.second) == (0, 0, 0), \
        f"宿主默认路径零点漂移：{loc}"


async def t31_partial_source_recovery_cache():
    """部分数据源失效→恢复：缓存不被不完整结果覆盖，失败不回退。"""
    fc = FakeCollector()
    spy = RenderSpy()
    fc.bind()
    spy.bind()
    try:
        app = make_app()
        plan = app.cfg.active_plan
        key7 = ("7d", plan, "")
        fc.rows[key7] = [_row("m-a"), _row("m-b")]
        async with app.run_test(size=(120, 40)) as pilot:
            app._history_tab.refresh_data = _noop_history
            tab = app._models_tab
            ok = await _wait_until(
                lambda: [r.model for r in tab._rows] == ["m-a", "m-b"],
                pilot, 5)
            assert ok, "完整统计未渲染"
            # 部分失败：只读到 1 行 + 告警——展示但不入缓存
            fc.rows[key7] = [_row("m-a")]
            fc.warn[key7] = (["wb 未找到（模拟）"], False)
            tab.refresh_data()
            ok = await _wait_until(
                lambda: [r.model for r in tab._rows] == ["m-a"], pilot, 5)
            assert ok, "部分失败结果未展示"
            assert "wb 未找到" in _static_text(tab._footer), \
                "部分失败告警未显示"
            assert len(tab._last_ok[key7][1]) == 2, \
                "不完整结果无条件覆盖了完整缓存"
            # 恢复：干净完整结果入缓存
            fc.rows[key7] = [_row("m-c"), _row("m-d")]
            fc.warn.pop(key7)
            tab.refresh_data()
            ok = await _wait_until(
                lambda: [r.model for r in tab._rows] == ["m-c", "m-d"],
                pilot, 5)
            assert ok, "恢复后未更新"
            # 硬失败：复用恢复后的完整缓存，不回退到更早、不重现已过期行
            fc.errors[key7] = RuntimeError("down again")
            tab.refresh_data()
            ok = await _wait_until(
                lambda: "读取失败" in _static_text(tab._footer), pilot, 5)
            assert ok
            assert [r.model for r in tab._rows] == ["m-c", "m-d"], \
                f"失败复用错误：{[r.model for r in tab._rows]}"
            assert "本轮读取失败，显示同条件上次成功结果" \
                in _static_text(tab._footer)
            # 缓存容量有界
            from app.ui.models_tab import _Query
            for i in range(12):
                tab._apply_result(
                    _Query("all", f"p{i}", "", None), [_row(f"m{i}")],
                    [], False)
            assert len(tab._last_ok) <= 8, \
                f"缓存容量无界：{len(tab._last_ok)}"
    finally:
        fc.restore()
        spy.restore()


def main() -> None:
    tests = [
        ("T16 slow collect spanning ticks renders",
         t16_slow_collect_survives_ticks),
        ("T17 switch range discards stale", t17_switch_range_discards_stale),
        ("T18 switch plan discards stale", t18_switch_plan_discards_stale),
        ("T19 rapid switches coalesce", t19_rapid_switches_coalesce),
        ("T20 failure keeps last-ok and marks",
         t20_failure_keeps_last_ok_and_marks),
        ("T21 recovery after failure", t21_recovery_after_failure),
        ("T22 today local day boundaries", t22_today_local_day_boundaries),
        ("T23 other timezones DST", t23_other_timezones_dst),
        ("T24 zero vs failure distinct", t24_zero_vs_failure_distinct),
        ("T25 pending runs without tick",
         t25_pending_runs_immediately_without_tick),
        ("T26 today cache not reused across midnight",
         t26_today_cache_not_reused_across_midnight),
        ("T27 pre-midnight slow task discarded",
         t27_premidnight_slow_task_discarded),
        ("T28 zero overrides nonzero cache",
         t28_zero_overrides_nonzero_cache),
        ("T29 rolling window expired data not reshowed",
         t29_rolling_window_expired_data_not_reshown),
        ("T30 default path DST", t30_default_path_dst),
        ("T31 partial source recovery cache",
         t31_partial_source_recovery_cache),
    ]
    failures = []
    for _, fn in tests:
        t0 = time.monotonic()
        try:
            if asyncio.iscoroutinefunction(fn):
                asyncio.run(fn())
            else:
                fn()
            print(f"PASS {fn.__name__} ({time.monotonic() - t0:.1f}s)")
        except Exception:
            traceback.print_exc()
            failures.append(fn.__name__)
            print(f"FAIL {fn.__name__}")
    print("=" * 40)
    if failures:
        print(f"FAILED: {failures}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
