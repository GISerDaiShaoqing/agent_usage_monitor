"""多后端网关（magpie 类）的模型 id 前缀路由。

magpie（usemagpie.ai 本地网关，127.0.0.1 监听）接入了多个 agent
（ZCode / DSH / OpenCode CLI / daiRH / VS Code Codex 等），各 agent
的本地账本里这些调用的 provider 记的是网关 id（如 "magpie"），不是
真实计费方；网关按模型 id 前缀转发到对应后端：

  codex/*        = chatgpt.com Codex 后端 → ChatGPT Plus 计费
  opencode-go/*  = OpenCode zen/go 网关   → OpenCode Go 计费
  deepseek/*     = DeepSeek 后端          → DeepSeek 平台计费

route_backend_prefix 把这类行重归属并剥掉路由前缀（前缀是路由元数据，
不是模型名，剥掉才能与直连调用同名合并）；非网关前缀原样返回。
注意：~/.codex rollout 的同款逻辑内联在 codex_reader（那里 plan_type
=plus 标记优先于前缀兜底，且网关代跑会话与 ZCode 侧账本会重复记账，
rollout 是 Plus 页唯一账本，ZCode 侧 gpt 行保持不路由防双计）。
"""
from __future__ import annotations

# 模型 id 前缀 → 账本 provider（与各套餐页的过滤前缀对齐）。
# 随网关目录真实扩充（如 kimi/、glm/ 出现时再加）。
BACKEND_PREFIX_ROUTES: tuple[tuple[str, str], ...] = (
    ("codex/", "openai"),               # ChatGPT Plus（Codex 后端）
    ("opencode-go/", "opencode-go"),    # OpenCode Go（zen/go 网关）
    ("deepseek/", "deepseek-account"),  # DeepSeek 平台
    # 网关目录也把 WorkBuddy 原生模型挂了出来（workbuddy/hy4flash-free）：
    # 其他 agent 经网关调用消耗 WorkBuddy 积分，剥前缀与直连行同键合并
    ("workbuddy/", "workbuddy"),
)


def route_backend_prefix(provider: str, model: str) -> tuple[str, str]:
    """(provider, model) → 重归属后的 (provider, model)。

    model 带已知后端前缀时返回 (目标 provider, 剥前缀模型名)；否则
    原样返回。provider/model 需为 str（调用方负责或直接传原值）。
    """
    provider = str(provider or "")
    model = str(model or "")
    for prefix, target in BACKEND_PREFIX_ROUTES:
        if model.startswith(prefix):
            return target, model[len(prefix):]
    return provider, model


# daiRH 行的 base_url 判定：这些域名是订阅计费网关，其余端点
# （实验室自建 vLLM/Ollama、127.0.0.1 mock 等）不消耗任何订阅额度。
# 随真实直连端点扩充。
_GATEWAY_HOSTS = ("opencode.ai", "api.deepseek.com", "open.bigmodel.cn",
                  "api.z.ai", "api.openai.com",
                  "generativelanguage.googleapis.com")
LOCAL_PROVIDER = "local"    # 自建/非订阅端点桶：仅 provider 过滤 "*" 时可见


def route_dairh_row(provider: str, model: str, base_url: str) -> tuple[str, str]:
    """daiRH 账本行归属：①模型前缀路由（magpie 目录）优先；②显式
    provider 尊重原值；③未路由且 base_url 指向自建/非订阅端点 →
    "local"；④无 base_url 的旧行维持缺省（daiRH 早期记录全部出自
    zen/go 网关期，provider 缺省 opencode-go）。"""
    provider = str(provider or "")
    model = str(model or "")
    routed = route_backend_prefix(provider, model)
    if routed != (provider, model):
        return routed
    if provider:
        return provider, model
    base_url = str(base_url or "")
    if not base_url:
        return "opencode-go", model
    host = base_url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    host = host.lower().rstrip(".")
    for gw in _GATEWAY_HOSTS:
        if host == gw or host.endswith("." + gw):
            return "opencode-go", model
    return LOCAL_PROVIDER, model
