"""配置管理：config.json 读写 + OpenCode Go API key 自动发现。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = APP_DIR / "config.json"
STORE_PATH = APP_DIR / "data" / "snapshots.db"

USER_HOME = Path.home()

# 默认换肤壁纸候选（留空 = 新用户默认不开换肤；在自己的 config.json 里填 background_image 即可启用）
DEFAULT_BG_CANDIDATES: list[Path] = []

# metrik 同款回退顺序：环境变量 > ZCode provider 配置 > OpenCode auth.json
ZCODE_PROVIDER_CONFIG = USER_HOME / ".zcode" / "v2" / "provider_config.json"
OPENCODE_AUTH_CANDIDATES = [
    USER_HOME / ".local" / "share" / "opencode" / "auth.json",
    Path(os_appdata := USER_HOME / "AppData" / "Roaming") / "opencode" / "auth.json",
]

ZCODE_DB_CANDIDATES = [
    USER_HOME / ".zcode" / "cli" / "db" / "db.sqlite",
]
OPENCODE_DB_CANDIDATES = [
    USER_HOME / ".local" / "share" / "opencode" / "opencode.db",
    (os_appdata) / "opencode" / "opencode.db",
]
# Codex CLI / 桌面端的 rollout 会话目录（JSONL）。WSL 内安装的 Codex 不在
# Windows 用户目录下，不可见（与 ZCode/OpenCode 的跨端边界一致）。
CODEX_SESSION_CANDIDATES = [
    USER_HOME / ".codex" / "sessions",
]
# Codex 登录态（auth_mode=chatgpt 时含 id_token JWT，其 claims 带订阅周期）。
# 只读解码，token 本身不落任何输出。
CODEX_AUTH_CANDIDATES = [
    USER_HOME / ".codex" / "auth.json",
]


def get_codex_app_server_cmd() -> str:
    """config.json 的 codex_app_server_cmd（空 = 自动发现 codex 二进制）。"""
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    v = data.get("codex_app_server_cmd") if isinstance(data, dict) else None
    return str(v or "").strip()


def _r_user_dir(package: str) -> Path:
    """复刻 tools::R_user_dir(package, "data") 的平台落位。

    Windows 实测（daiRH 作者机器）= %APPDATA%\\R\\data\\R\\<pkg>，即
    Roaming 而非 rappdirs 默认的 Local；unix/macOS 按 R 的 XDG 约定带 R 段。
    """
    import os
    import sys
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(USER_HOME / "AppData" / "Roaming")
        return Path(base) / "R" / "data" / "R" / package
    if sys.platform == "darwin":
        return USER_HOME / "Library" / "Application Support" / "R" / package
    base = os.environ.get("XDG_DATA_HOME") or str(USER_HOME / ".local" / "share")
    return Path(base) / "R" / package


# daiRH（R 包直连客户端）的 token 用量账本：每次模型请求后追加一行 jsonl，
# 行 schema 见 app/readers/dairh_reader.py。直连调用不落任何 agent 数据库，
# 这个文件是 DaiPulse 统计它的唯一通道。~/.daiRH/usage.jsonl 为早期契约位兜底。
DAIRH_USAGE_CANDIDATES = [
    _r_user_dir("daiRH") / "usage" / "usage.jsonl",
    USER_HOME / ".daiRH" / "usage.jsonl",
]


def dsh_home() -> Path:
    """DSH（DeepSeek Harness）数据主仓。DSH_HOME 环境变量可指到别处
    （metrik 同款规则），如重定向过需改回这里发现。"""
    import os
    custom = os.environ.get("DSH_HOME")
    return Path(custom) if custom else USER_HOME / ".dsh"


def workbuddy_project_roots() -> list[Path]:
    """WorkBuddy/CodeBuddy CLI 会话转录目录（只读解析，第 6 用量源）。
    桌面端把内置 CLI 的 home 重定向到 ~/.workbuddy；CODEBUDDY_CONFIG_DIR
    环境变量重定向时优先；~/.codebuddy 为 CodeBuddy CLI 用户的落位。"""
    import os
    roots: list[Path] = []
    env = os.environ.get("CODEBUDDY_CONFIG_DIR")
    if env:
        roots.append(Path(env) / "projects")
    roots.append(USER_HOME / ".workbuddy" / "projects")
    roots.append(USER_HOME / ".codebuddy" / "projects")
    out: list[Path] = []
    for r in roots:
        if r not in out:
            out.append(r)
    return out


@dataclass
class Config:
    api_key: str = ""                # 留空则自动发现
    zcode_token: str = ""            # ZCode Start Plan 的 JWT 手动覆盖（留空自动发现）
    workbuddy_refresh_token: str = ""  # WorkBuddy 扫码 OAuth 的 refreshToken（约半年一换，accessToken 自动续期）
    workbuddy_uid: str = ""          # 可选：X-User-Id 头（留空自动经 /v2/plugin/account 补齐）
    workbuddy_cookie: str = ""       # 备用：官网 Cookie（粘整段抓包 cURL 亦可，自动提取 session/session_2）
    poll_interval: int = 60          # 额度轮询秒数
    refresh_interval: int = 30       # UI 刷新秒数
    provider_filter: str = ""        # 空为当前套餐默认；"*"全部；其它=provider 前缀
    active_plan: str = "opencode-go"  # 当前套餐（s 键/设置页切换）
    background_image: str = ""       # 换肤背景图路径（空=不换肤）
    background_dim: float = 0.35     # 背景压暗程度 0-1（越小越亮）
    widget_width: int = 340          # 悬浮小部件宽(px)
    widget_height: int = 210         # 悬浮小部件高(px)
    widget_opacity: float = 0.92     # 小部件整体不透明度 0-1
    widget_topmost: bool = True      # 小部件置顶
    discovered_key: str = field(default="", repr=False)
    discovered_from: str = ""

    def save(self) -> None:
        CONFIG_PATH.write_text(
            json.dumps({k: v for k, v in asdict(self).items()
                        if k not in ("discovered_key", "discovered_from")},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def load_config() -> Config:
    cfg = Config()
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            for f in ("api_key", "zcode_token", "workbuddy_refresh_token",
                      "workbuddy_uid", "workbuddy_cookie", "poll_interval",
                      "refresh_interval", "provider_filter", "active_plan",
                      "background_image", "background_dim", "widget_width",
                      "widget_height", "widget_opacity", "widget_topmost"):
                if f in data:
                    setattr(cfg, f, data[f])
        except (json.JSONDecodeError, OSError):
            pass
    else:
        # 首次生成：配置好候选壁纸则直接启用换肤
        if DEFAULT_BG_CANDIDATES:
            cfg.background_image = str(DEFAULT_BG_CANDIDATES[0])
        cfg.save()
    cfg.discovered_key, cfg.discovered_from = discover_api_key(cfg.api_key)
    return cfg


def discover_api_key(explicit: str = "") -> tuple[str, str]:
    """返回 (key, 来源描述)。explicit 非空时直接用。"""
    if explicit:
        return explicit, "手动配置"
    import os
    env = os.environ.get("OPENCODE_GO_API_KEY")
    if env:
        return env, "环境变量 OPENCODE_GO_API_KEY"
    for path, getter in _credential_sources():
        try:
            key = getter(path)
            if key:
                return key, str(path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return "", ""


def _credential_sources():
    def from_zcode(path: Path) -> str:
        data = json.loads(path.read_text(encoding="utf-8"))
        # config.providerConfigRules.providerRules[] 中
        # providerId 以 opencode-go 开头的条目
        rules_cfg = data.get("config", {}).get("providerConfigRules", {})
        rules = (rules_cfg.get("providerRules", [])
                 if isinstance(rules_cfg, dict) else rules_cfg)
        for rule in rules or []:
            if not isinstance(rule, dict):
                continue
            pid = rule.get("providerId", "")
            if pid.startswith("opencode-go"):
                access = rule.get("config", {}).get("access", {})
                if access.get("type") == "api-key" and access.get("apiKey"):
                    return access["apiKey"]
        return ""

    def from_opencode_auth(path: Path) -> str:
        data = json.loads(path.read_text(encoding="utf-8"))
        # opencode auth.json：API key 落 provider id "opencode"（type "api"）；
        # "opencode-go" 为旧约定预留。OAuth 登录项没有 key 字段，自然跳过。
        for entry_id in ("opencode-go", "opencode"):
            entry = data.get(entry_id) or {}
            if not isinstance(entry, dict):
                continue
            if (entry.get("key")
                    and str(entry.get("type") or "").lower()
                    in ("api_key", "api")):
                return entry["key"]
        return ""

    yield ZCODE_PROVIDER_CONFIG, from_zcode
    for p in OPENCODE_AUTH_CANDIDATES:
        yield p, from_opencode_auth


ZCODE_V2_CONFIG = USER_HOME / ".zcode" / "v2" / "config.json"
OPENCODE_GATEWAY_MARK = "opencode.ai/zen/go"


def discover_provider_ids() -> tuple[str, ...]:
    """发现指向 OpenCode Go 网关的 provider_id 集合。

    1) provider_config.json 中 providerId 以 opencode-go 开头的
    2) v2/config.json 自定义 provider 中 baseURL 含 opencode.ai/zen/go 的（含 UUID id）

    "opencode-go" 恒在首位：magpie 类网关行按模型前缀重归属后的
    provider 就是这个裸值（app/backend_route.py），要能命中过滤。
    """
    ids: list[str] = ["opencode-go"]
    try:
        data = json.loads(ZCODE_PROVIDER_CONFIG.read_text(encoding="utf-8"))
        rules_cfg = data.get("config", {}).get("providerConfigRules", {})
        rules = (rules_cfg.get("providerRules", [])
                 if isinstance(rules_cfg, dict) else rules_cfg)
        for rule in rules or []:
            if isinstance(rule, dict) and rule.get("providerId", "").startswith("opencode-go"):
                ids.append(rule["providerId"])
    except (OSError, ValueError):
        pass
    try:
        v2 = json.loads(ZCODE_V2_CONFIG.read_text(encoding="utf-8"))
        for pid, entry in (v2.get("provider") or {}).items():
            base = str((entry or {}).get("options", {}).get("baseURL", ""))
            if OPENCODE_GATEWAY_MARK in base:
                ids.append(str(pid))
    except (OSError, ValueError):
        pass
    return tuple(dict.fromkeys(ids))


def find_db() -> tuple[Path | None, Path | None]:
    """返回 (zcode_db, opencode_db) 中存在的第一个路径。"""
    def first(paths: list[Path]) -> Path | None:
        for p in paths:
            if p.exists():
                return p
        return None
    return first(ZCODE_DB_CANDIDATES), first(OPENCODE_DB_CANDIDATES)


# ZCode Start Plan 相关 provider（模型页用量统计的过滤前缀）。
# 运行时 provider_id 会带 builtin:/account: 两种前缀，成对注册。
DEFAULT_START_PLAN_PREFIXES = (
    "builtin:bigmodel-start-plan", "account:bigmodel-start-plan",
    "builtin:zai-start-plan", "account:zai-start-plan",
)


def discover_zcode_plan_providers() -> tuple[str, ...]:
    """发现 ZCode Start Plan 的 provider_id 集合。

    扫描 v2/config.json：id 含 start-plan、或 baseURL 指向 zcode-plan
    网关的 provider，同时产出 builtin:/account: 两种运行时形态。
    """
    ids: list[str] = []
    try:
        v2 = json.loads(ZCODE_V2_CONFIG.read_text(encoding="utf-8"))
        for pid, entry in (v2.get("provider") or {}).items():
            pid = str(pid)
            base = str((entry or {}).get("options", {}).get("baseURL", ""))
            if "start-plan" in pid or "/zcode-plan" in base:
                ids.append(pid)
                if pid.startswith("builtin:"):
                    ids.append("account:" + pid[len("builtin:"):])
    except (OSError, ValueError):
        pass
    return tuple(dict.fromkeys(ids)) or DEFAULT_START_PLAN_PREFIXES
