# -*- coding: utf-8 -*-
"""小部件本地部署页饼图回归（T32–T33）：纯标准库 + tkinter 画布直跑。

T32 复现线上实测场景：qwen3.5:9b 2 次/1014 次占 0.71°，旧固定 0.5°
阈值下该末片被画出来，两径向端点落进同一像素，GDI 把 pieslice 退化
成整圆填充，最后画把整个饼盖成自己的颜色。修复后按饼径几何阈值跳
过——画布上不得再出现该片。T33 锁正常路径：中大片逐片角度正确、
末片收口闭合、图例 <1% 如实显示。全程不触真实库，不写任何文件。
"""
from __future__ import annotations

import math
import sys
import time
import tkinter
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import widget as wmod

FAILURES: list[str] = []

# 与 2027-01-02 实测截图同构的数据（仅模型名/调用次数/token 数，无凭据无内容）
SHOT_STATS = {"tokens": 4_546_653, "requests": 1014,
              "top": [("mock-model", 823, 1646),
                      ("qwen4-35b-a3b-compact.strata", 189, 4_463_681),
                      ("qwen3.5:9b", 2, 81_326)]}


def _shim(w: int = 280, h: int = 200):
    root = tkinter.Tk()
    root.withdraw()
    canvas = tkinter.Canvas(root, width=w, height=h)
    return root, canvas, SimpleNamespace(canvas=canvas, _w=w, _h=h)


def _arcs(canvas: tkinter.Canvas) -> list[tuple[float, float, str]]:
    return [(float(canvas.itemcget(i, "start")),
             float(canvas.itemcget(i, "extent")),
             str(canvas.itemcget(i, "fill")))
            for i in canvas.find_all() if canvas.type(i) == "arc"]


def _texts(canvas: tkinter.Canvas) -> str:
    return " | ".join(str(canvas.itemcget(i, "text")) for i in canvas.find_all()
                      if canvas.type(i) == "text")


def t32_pie_tiny_last_slice_not_full_circle() -> None:
    """0.71° 末片必须跳过：画布上不得出现其颜色的 arc（旧病=整圆盖饼）。"""
    root, canvas, shim = _shim()
    try:
        wmod.QuotaWidget._draw_local_stats(shim,
                                           SimpleNamespace(stats=SHOT_STATS))
        arcs = _arcs(canvas)
        orange = wmod.PIE_COLORS[2]           # qwen3.5:9b（第 3 顺位）配色
        assert not [a for a in arcs if a[2] == orange], \
            f"退化小片仍被画出（整圆盖饼根源）: {arcs}"
        assert not [a for a in arcs if a[2] == wmod.PIE_OTHER], \
            "top 覆盖全部调用时不应出现'其他'灰片"
        # 正常两大片照画：蓝 292.19° 从 12 点起、绿 67.10° 接续
        blue = [a for a in arcs if a[2] == wmod.PIE_COLORS[0]]
        green = [a for a in arcs if a[2] == wmod.PIE_COLORS[1]]
        assert len(blue) == 1 and len(green) == 1, arcs
        assert abs(blue[0][0] - 90.0) < 1e-6, blue
        assert abs(blue[0][1] + 292.19) < 0.01, blue
        assert abs(green[0][1] + 67.10) < 0.01, green
        # 几何自洽：0.71° 弦长在全部允许饼径下 <1px（两径向点同像素 →
        # GDI 整圆退化的实拍区间）；阈值角弦长 ≥2px（不同像素可安全绘制）
        for d in (44, 60, 78):
            thr = math.degrees(2.0 * math.asin(2.0 / d))
            assert d * math.sin(math.radians(0.71 / 2)) < 1.0
            assert d * math.sin(math.radians(thr / 2)) > 1.9
    finally:
        root.destroy()


def t33_pie_normal_slices_and_legend_sub1pct() -> None:
    """无退化片时逐片角度正确；0.36° 末片跳过；图例 <1% 不显示 0%。"""
    root, canvas, shim = _shim()
    try:
        stats = {"tokens": 999, "requests": 1000,
                 "top": [("a", 500, 0), ("b", 400, 0), ("c", 99, 0),
                         ("d", 1, 0)]}
        wmod.QuotaWidget._draw_local_stats(shim, SimpleNamespace(stats=stats))
        arcs = _arcs(canvas)
        # a 50%→180°、b 40%→144°、c 9.9%→35.64°；末片 d 0.36° 低于几何
        # 阈值被跳过（收口份额随之作废，留暗缝由描边盖住）
        assert len(arcs) == 3, arcs
        assert abs(arcs[0][1] + 180.0) < 0.01, arcs
        assert abs(arcs[1][1] + 144.0) < 0.01, arcs
        assert abs(arcs[2][1] + 35.64) < 0.01, arcs
        texts = _texts(canvas)
        assert "50% · 500 次" in texts and "40% · 400 次" in texts
        assert "10% · 99 次" in texts
        assert "<1% · 1 次" in texts and "0% · 1 次" not in texts
    finally:
        root.destroy()


TESTS = [t32_pie_tiny_last_slice_not_full_circle,
         t33_pie_normal_slices_and_legend_sub1pct]


def main() -> int:
    ok = True
    for fn in TESTS:
        t0 = time.perf_counter()
        try:
            fn()
            print(f"PASS {fn.__name__} ({time.perf_counter() - t0:.1f}s)")
        except Exception as exc:                     # noqa: BLE001
            ok = False
            import traceback
            print(f"FAIL {fn.__name__}: {exc!r}")
            traceback.print_exc()
            FAILURES.append(fn.__name__)
    print("=" * 50)
    print("ALL PASS" if ok else f"FAILED: {FAILURES}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
