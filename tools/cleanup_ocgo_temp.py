#!/usr/bin/env python
r"""历史残留清理：旧版 DaiPulse 泄漏的 %TEMP%\ocgo_* / ocgo_oc_* 临时库副本。

背景：旧版读取器每次刷新都把源库（含 WAL）整份拷到 %TEMP%\ocgo_*（和
opencode 的 ocgo_oc_*），读后从不删除——实测约 63 秒新增 5 个、每批
~95MB，两天堆出 64GB。新版读取器（app/readers/dbread.py）已改为 WAL
只读直连、全程零文件复制，不再产生任何临时文件。

用法：
    python tools/cleanup_ocgo_temp.py                 # dry-run（默认，只列不删）
    python tools/cleanup_ocgo_temp.py --apply         # 实删（先看 dry-run 预览）
    python tools/cleanup_ocgo_temp.py --temp-dir DIR  # 指定扫描根（测试沙箱）

安全原则（每一条都是硬约束，不满足即跳过并给原因）：
  - 扫描根（%TEMP%）本身不能是重解析点；只看它的直接子目录，不递归；
  - 候选目录名必须匹配旧版 mkdtemp 前缀 ocgo_<rand> / ocgo_oc_<rand>；
  - 目录内容只能是旧版拷贝副本的固定组合（.db/.sqlite 及其 -wal/-shm），
    每个 .db/.sqlite 必须带 SQLite 文件头；出现任何陌生文件、子目录、
    链接/联接 → 跳过；
  - 每个 .db/.sqlite 必须空闲（SQLite 锁区字节段探测）；探测失败 → 视为
    占用/未知，跳过；
  - --apply 前要求没有 pythonw/python 进程在跑（防误删在用副本）；
  - 删除前对解析后的绝对路径再做一次"确实在扫描根直接子目录内"校验；
  - 任何无法确认归属或使用状态的目标一律不动。
绝不触碰 %TEMP% 本身或任何无关路径；绝不跟随符号链接/目录联接。
"""
from __future__ import annotations

import argparse
import os
import re
import stat as stat_mod
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

LEGACY_NAME_RE = re.compile(r"^ocgo(?:_oc)?_[A-Za-z0-9_]{1,16}$")
SQLITE_MAGIC = b"SQLite format 3\x00"
# 旧版副本的固定文件组合：源库原名（db.sqlite / opencode.db / <会话>.db）
# 及其 -wal / -shm
_DB_NAME_RE = re.compile(r"^.+\.(db|sqlite)$", re.IGNORECASE)
_DB_SIDE_RE = re.compile(r"^.+\.(db|sqlite)-(wal|shm)$", re.IGNORECASE)


# ---- 文件系统 / 进程助手（本工具自带；读取层 dbread 已不做任何文件操作） ----

def is_reparse(p: Path) -> bool:
    """符号链接 / 目录联接等重解析点。状态不可读按"是"处理（保守）。"""
    try:
        st = p.stat(follow_symlinks=False)
    except OSError:
        return True
    if p.is_symlink():
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag) or bool(
        getattr(st, "st_file_attributes", 0) & stat_mod.FILE_ATTRIBUTE_REPARSE_POINT)


def dir_size(path: Path) -> int:
    total = 0
    try:
        for p in path.iterdir():
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
    except OSError:
        pass
    return total


def rmtree_retry(path: Path, attempts: int = 3, delay: float = 0.1) -> bool:
    """有限次数删除；Windows 句柄短暂占用时小睡重试。仍失败返回 False。"""
    for i in range(attempts):
        try:
            import shutil
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if i + 1 < attempts:
                time.sleep(delay)
    return False


def python_processes_running() -> list[str] | None:
    """正在运行的 python / pythonw 进程名列表。

    查询失败返回 None（调用方按"状态未知"处理，拒绝执行删除）——
    绝不把"查不到"当成"没有进程"。
    """
    if os.name != "nt":
        try:
            out = subprocess.run(["ps", "-eo", "comm"], capture_output=True,
                                 text=True, encoding="utf-8",
                                 errors="replace").stdout
        except Exception:
            return None
        if out is None:
            return None
        return [ln.strip() for ln in out.splitlines()
                if ln.strip().startswith(("python", "Python"))][:5]
    names: list[str] = []
    try:
        for image in ("pythonw.exe", "python.exe"):
            out = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {image}",
                 "/FO", "CSV", "/NH"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace").stdout
            if out is None:
                return None
            for ln in out.splitlines():
                ln = ln.strip()
                if ln.startswith('"'):
                    names.append(ln.split('","')[0].strip('"'))
    except Exception:
        return None
    return names


def _sqlite_idle(path: Path) -> bool:
    r"""True=无 SQLite 锁持有者；False=被占用或探测失败（跳过）。

    SQLite 的锁落在文件内固定字节区：能对 0x40000000 处上独占锁就说明
    当前没有连接持锁。非 Windows 平台不做探测（POSIX 删打开中的文件安全）。
    """
    if os.name != "nt":
        return True
    import msvcrt
    try:
        fd = os.open(str(path), os.O_RDWR | os.O_BINARY)
    except OSError:
        return False
    try:
        os.lseek(fd, 0x40000000, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


@dataclass
class Item:
    path: Path
    size: int = 0
    ctime: float = 0.0
    category: str = ""        # eligible / busy / unknown / reparse
    reason: str = ""


def classify(d: Path, root: Path) -> Item:
    """对单个候选目录做归属判定。任何不确定 → 非 eligible。"""
    it = Item(path=d)
    try:
        st = d.stat()
    except OSError as exc:
        it.category, it.reason = "unknown", f"状态不可读（{exc}）"
        return it
    it.ctime = getattr(st, "st_ctime", st.st_mtime)
    # 重解析点先查（resolve 会把 junction 解析到目标路径，导致误判成
    # "不在扫描根内"；stat(follow_symlinks=False) 不会跟随）
    if not d.is_dir() or is_reparse(d):
        it.category, it.reason = "reparse", "非目录/符号链接/目录联接"
        return it
    # 规范化后再验证：解析后的绝对路径必须是扫描根的直接子目录
    try:
        resolved = d.resolve(strict=True)
        root_resolved = root.resolve(strict=True)
    except OSError as exc:
        it.category, it.reason = "unknown", f"路径解析失败（{exc}）"
        return it
    if resolved.parent != root_resolved or resolved == root_resolved:
        it.category, it.reason = "unknown", "规范化后不在扫描根直接子目录内"
        return it
    try:
        entries = list(d.iterdir())
    except OSError as exc:
        it.category, it.reason = "unknown", f"列目录失败（{exc}）"
        return it
    dbs: list[Path] = []
    for e in entries:
        if e.is_dir() or e.is_symlink() or is_reparse(e):
            it.category, it.reason = ("reparse" if (e.is_symlink() or is_reparse(e))
                                      else "unknown"), f"含子目录/链接 {e.name}"
            return it
        if not e.is_file():
            it.category, it.reason = "unknown", f"含非普通文件 {e.name}"
            return it
        name = e.name
        if _DB_NAME_RE.match(name):
            dbs.append(e)
            continue
        if _DB_SIDE_RE.match(name):
            continue
        it.category, it.reason = "unknown", f"含未知条目 {e.name}"
        return it
    if not dbs:
        it.category, it.reason = "unknown", "没有数据库（无法确认归属）"
        return it
    for db in dbs:
        try:
            with open(db, "rb") as f:
                if f.read(16) != SQLITE_MAGIC:
                    it.category, it.reason = "unknown", f"{db.name} 非 SQLite"
                    return it
        except OSError as exc:
            it.category, it.reason = "unknown", f"{db.name} 不可读（{exc}）"
            return it
        if not _sqlite_idle(db):
            it.category, it.reason = "busy", f"{db.name} 被占用/锁探测失败"
            return it
    it.category = "eligible"
    it.size = dir_size(d)
    return it


def scan(root: Path) -> tuple[list[Item], str | None]:
    """扫描根 → (候选条目列表, 根目录不可用的原因)。"""
    root_error: str | None = None
    try:
        if is_reparse(root):
            root_error = "扫描根本身是重解析点（拒绝扫描）"
            return [], root_error
        candidates = sorted(root.iterdir())
    except OSError as exc:
        return [], f"无法列扫描根：{exc}"
    items = [classify(d, root) for d in candidates if LEGACY_NAME_RE.match(d.name)]
    return items, None


def main_apply_items(items: list[Item], root: Path) -> tuple[int, int, int]:
    """对给定的合格条目执行删除。返回 (成功数, 失败数, 回收字节)。

    删除前再做一次归属 + 规范化路径校验（classify 与 apply 之间目录
    可能被替换）。
    """
    ok = fail = freed = 0
    for it in items:
        again = classify(it.path, root)
        if again.category != "eligible":
            fail += 1
            print(f"  跳过（删除前复核未通过：{again.reason or again.category}）："
                  f"{it.path.name}")
            continue
        if rmtree_retry(it.path, attempts=3, delay=0.1):
            ok += 1
            freed += again.size
        else:
            fail += 1
            print(f"  删除失败（留给下次）：{it.path.name}")
    return ok, fail, freed


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true",
                    help="实际删除合格目录（默认 dry-run 只列出）")
    ap.add_argument("--temp-dir", default=None,
                    help="扫描根（默认系统 %%TEMP%%；测试用）")
    ap.add_argument("--list-all", action="store_true",
                    help="列出全部目录明细（默认每类最多 10 条）")
    args = ap.parse_args()

    root = Path(args.temp_dir) if args.temp_dir else Path(tempfile.gettempdir())
    print(f"扫描根：{root}")
    items, root_error = scan(root)
    if root_error:
        print(root_error)
        return 2

    by_cat: dict[str, list[Item]] = {}
    for it in items:
        by_cat.setdefault(it.category, []).append(it)
    eligible = by_cat.get("eligible", [])
    busy = by_cat.get("busy", [])
    unknown = by_cat.get("unknown", [])
    reparse = by_cat.get("reparse", [])
    times = [it.ctime for it in items if it.ctime]

    print(f"匹配 ocgo_*/ocgo_oc_* 目录：{len(items)} 个")
    print(f"  ├ 可清理（旧版 DaiPulse 副本且空闲）：{len(eligible)} 个"
          f" · {sum(i.size for i in eligible) / 1048576:.1f} MiB")
    print(f"  ├ 被占用/锁探测失败（跳过）：{len(busy)} 个"
          f" · {sum(i.size for i in busy) / 1048576:.1f} MiB")
    print(f"  ├ 含未知内容/无法确认归属（跳过）：{len(unknown)} 个")
    print(f"  ├ 符号链接/目录联接（跳过）：{len(reparse)} 个")
    if times:
        lo = datetime.fromtimestamp(min(times)).strftime("%Y-%m-%d %H:%M")
        hi = datetime.fromtimestamp(max(times)).strftime("%Y-%m-%d %H:%M")
        print(f"  创建时间范围：{lo} ～ {hi}")

    limit = 99999 if args.list_all else 10
    for label, cat in (("可清理", eligible), ("被占用", busy),
                       ("未知内容", unknown), ("链接/联接", reparse)):
        if cat:
            print(f"  [{label}]")
            for it in cat[:limit]:
                extra = f" · {it.size / 1048576:.1f} MiB" if it.size else ""
                print(f"    {it.path.name}{extra}"
                      + (f"（{it.reason}）" if it.reason else ""))
            if len(cat) > limit:
                print(f"    …共 {len(cat)} 个（--list-all 看全部）")

    if not args.apply:
        print("dry-run：本次没有删除任何文件。确认预览无误后加 --apply 执行。")
        return 0

    try:
        running = python_processes_running()
    except Exception:
        running = None
    if running is None:
        print("进程查询失败（状态未知）——拒绝执行 --apply。")
        return 2
    if running:
        print(f"检测到 Python 进程在运行（{', '.join(running[:3])}）——"
              f"请先退出 DaiPulse 悬浮窗/TUI 再执行 --apply（防误删在用副本）。")
        return 2
    ok, fail, freed = main_apply_items(eligible, root)
    print(f"--apply 完成：删除 {ok} 个目录，回收 {freed / 1048576:.1f} MiB"
          f"（跳过/失败 {fail} 个）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
