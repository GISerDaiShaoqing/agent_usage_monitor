<p align="center">
  <img src="assets/logo.png" width="128" alt="DaiPulse logo — 绿色圆点上的白色心率折线（托盘图标同款）">
</p>

# DaiPulse — AI 编码订阅额度脉搏

**DaiPulse** 为 AI 编码订阅做"脉搏监护"，当前覆盖：

- **OpenCode Go**：5 小时 / 每周 / 每月三窗口额度（官方 /usage 端点，60s 轮询）
- **智谱 GLM**（三页合一）：Start Plan 免费 token（GLM-5.3 / GLM-5.3-Flash 两个 token 池各自的额度与到期）+ GLM/Z.ai Coding Plan 的分模型用量（额度接口待接入）
- **DeepSeek 平台账户**（经 DSH 零配置复用）：余额（充值主钱包 + 赠币）轮询与历史
- **WorkBuddy（腾讯 CodeBuddy）**：积分总余额 + 分组明细（官方命名，全 0 组自动隐藏）+ 到期时间（只计存活包，已耗尽死包不污染"最早到期"）（免装客户端：扫码 OAuth refreshToken 长期凭据，官网 Cookie 备用）
- **ChatGPT Plus**：Codex 的 5 小时 / 每周两个限流窗口 + ChatGPT 登录产生的分模型用量（实时线拉起本地 codex app-server——Codex 自行向后端拉取、与扩展界面同源同值，凭据不经手；rollout 本地解析兜底）
- **Antigravity**（Google 订阅）：5 小时 / 每周两窗口，每窗口下挂 Gemini 与 Claude/GPT 双池分条（剩余列逐池分色"剩余G%/3P%"，主倒计时取最早到期池——两池重置线可能分叉；本地语言服务器 RPC 实时线，Google 凭据全程由其语言服务器持有、本工具零凭据经手；需桌面端在运行，见「订阅套餐切换」节）
- 分模型 token 使用统计（ZCode + OpenCode + Codex 本地数据源，另有 daiRH 账本 / DSH 记录 / WorkBuddy 转录 / Antigravity 会话库作第 4/5/6/7 源）
- **本地部署**：自建/非订阅端点调用（实验室 vLLM/Ollama、本地 mock 等）单列一页（最后一位）——不消耗订阅额度、无额度窗口，额度页/小部件改为累计统计视图（全时段累计 token、调用次数，小部件正文画按调用次数占比的模型饼图：Top5+其他、图例带占比与次数，托盘/图标用中性蓝而非告警色），模型页统计 `local` 桶行
- 预留槽位：智谱 GLM Coding Plan / Z.ai / Kimi 的额度接口待接入，模型页用量已可追踪

纯只读、零侵入：不改变任何现有配置，不要求 cookie，唯一写入的是本目录下的 `data/snapshots.db`（额度历史快照）与自身 `config.json`。分模型用量统计全部为本机文件的离线解析，零网络；对外网络请求**只有各套餐的官方额度/余额查询**（OpenCode Go `/usage`、ZCode 余额兜底、DeepSeek 余额、WorkBuddy 积分——其中 DeepSeek 复用 DSH 的本地凭据 token、WorkBuddy 用扫码 OAuth 的 refreshToken 或官网 Cookie（二选一，见「订阅套餐切换」节），凭据仅随请求头发给各自官方服务器，不落盘、不转发任何第三方）。ChatGPT Plus / Antigravity 两条实时线更进一步：本工具只连 127.0.0.1 上的本地进程（codex app-server / Antigravity 语言服务器），出网流量由这两个应用按其自身逻辑自理。**SQLite 读取层**（`app/readers/dbread.py`）：一律 WAL 只读直连（`mode=ro` + `query_only`，**全程零文件复制**、源库零副作用、不 checkpoint），单次读内多条 SELECT 落在同一个只读事务（不会读到写入中间的不一致状态）；瞬时锁抖动有限重试（首次等满 busy_timeout，重试改短超时快探，锁死单库封顶 ~2.6s），永久性错误（缺表/缺字段/损坏）立即上报不重试；读取失败由上层沿用上次成功结果并告警，不显示成归零，也**不产生任何临时文件**（历史版本曾把整库逐轮拷到 `%TEMP%\ocgo_*` 造成磁盘泄漏——两代修复后彻底取消文件复制；遗留目录用 `python tools/cleanup_ocgo_temp.py` 先 dry-run 预览再 `--apply` 清理）。名字：**Dai = D + AI**（作者 sqdai），Pulse = 额度池的"脉象"，低额度即"心跳报警"（托盘图标绿/黄/红随最紧急窗口变色）。

| 项目    | 信息                                                         |
|:--------|:-------------------------------------------------------------|
| 作者    | Shaoqing Dai                                                 |
| 主页    | <https://gisersqdai.top/mycv/>                               |
| GitHub  | [@GISerDaiShaoqing](https://github.com/GISerDaiShaoqing)     |
| E-mail  | <dsq1993qingge@163.com>                                      |
| ORCID   | [0000-0003-0858-4728](https://orcid.org/0000-0003-0858-4728) |
| License | MIT                                                          |

---

## 致谢：本项目的核心思路来自 [keros68/metrik](https://github.com/keros68/metrik)

**特别感谢 [metrik](https://github.com/keros68/metrik) 的作者。** 在动手设计这个工具之前，我调研了多种获取 OpenCode Go 用量的方案（网页控制台 cookie 探测、本地代理记账等），最终是 metrik 的实现给出了两个决定性的答案，本项目的数据层几乎完全沿着它的路线构建：

1. **官方额度端点**：`GET https://opencode.ai/zen/go/v1/usage`，用 `Authorization: Bearer <API key>` 即可拿到 5 小时（rolling）/ 每周（weekly）/ 每月（monthly）三个窗口的已用百分比与重置时间——这是官方控制台在用的同一套接口，无需登录 cookie。metrik 的 `coding_quota.rs` 是我确认该端点用法（凭据发现顺序、响应解析、错误处理）时的关键参考。

2. **本地存储离线解析**：官方端点只提供三窗口百分比、没有分模型明细。metrik 的方案是不做任何网络请求、也不需要登录态，直接只读解析本机数据库（OpenCode 的 `opencode.db`、ZCode 的 `db.sqlite` 的 `model_usage` 表）来重建逐请求的 token 明细。本项目沿用了这一"零侵入、纯离线"的哲学：`app/readers/` 的数据源选择、`input_tokens` 已含缓存读写的拆分归一化（`input_uncached = max(0, input - cache_read - cache_write)`）等细节都参考了 metrik 的适配器实现。

3. **凭据自动发现**：从本机已有的明文凭据文件（环境变量、ZCode provider 配置、OpenCode `auth.json`）按优先级自动发现 API key，而不是要求用户手动粘贴——这一回退链的思路同样来自 metrik。

本项目为独立实现（Python/Textual/tkinter），未复制 metrik 的任何源码；metrik 本身是 Tauri 桌面应用，功能也更全面（多 Agent、热力图、CSV 导出、多设备同步），如果你需要这些能力，请直接使用 metrik。metrik 采用 AGPL-3.0 许可证，本项目仅参考了其公开文档与设计思路。

---

## 安装与运行

### 0. 前提：本机需要一个可用的 Python

本工具是**纯脚本形态**（暂无免安装 exe，打包属搁置备忘），需要 CPython ≥ 3.10（本项目在 3.12 上开发实测）。安装其一即可：

- **Windows**：[python.org](https://www.python.org/downloads/) 安装包或 Miniconda/Anaconda。
  ⚠️ Microsoft Store 的 "python" 是跳转安装页的占位程序，启动脚本已自动跳过；
  若你装的是 conda 且不在默认路径，用下文的 `PYTHON_PATH` 指定解释器。
- **Linux / macOS**：发行版 `python3` 或 conda。Linux 上**小部件需要 tkinter**
  （Debian/Ubuntu: `sudo apt install python3-tk`；Fedora: `sudo dnf install python3-tkinter`；conda 自带 `tk`）。

第三方依赖只有 `textual`（TUI）、`httpx`（API 请求）、`Pillow`（图片皮肤），见 `requirements.txt`——安装一次即可。

### 1. 获取代码

```bash
git clone <本仓库地址> opencodego_usage_monitor
cd opencodego_usage_monitor
```

### 2. 一键环境安装（可选，全新机器）

```bat
:: Windows——双击执行；没有可用 Python 时自动 winget 安装官方 CPython 3.12，再装依赖
install.bat
```
```bash
# Linux / macOS——自检 python3 / tkinter，缺失时直接打印对应发行版的安装命令
./install.sh
```

装完即"环境就绪"，接下来按 §3 启动。注意：Windows 上的 Git Bash 用户请用 `install.bat`
（Git Bash 的 PATH 里通常没有 conda Python，`install.sh` 会正确提示你回 bat）。

### 3. 启动（解释器探测与装依赖全自动）

```bat
:: Windows——双击或命令行执行
run.bat
```
```bash
# Linux / macOS
./run.sh
```

启动脚本会依次完成：

1. **找解释器**：Windows 按 `PYTHON_PATH` 手动指定 → `where python`（跳过 WindowsApps 占位符）→ `~/.conda/environments.txt` 里的 conda 环境 → 常见 conda 安装位置；Linux/macOS 按 `PYTHON_PATH` → `python3` → `python`。
2. **核对环境**：Linux 先验证 tkinter，缺了会直接给出对应发行版的安装命令。
3. **装依赖**：`python -c "import textual, httpx, PIL"` 失败时自动执行
   `pip install -r requirements.txt`（首次运行约需一两分钟，之后再启动即瞬间跳过）。
4. **后台运行**：Windows 用 `pythonw` 启动小部件（无残留控制台窗口）；
   Linux/macOS 用 `nohup` 脱离终端（关闭终端它也活着）。

在**小部件右键菜单**里可打开 **TUI 仪表盘**（新开一个终端窗口）。

### 4. 手动部署（可选：venv 隔离环境）

不自动用脚本、或想用干净环境时：

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -X utf8 -m app.widget     # 小部件前台运行（调试看实时输出）
python -X utf8 -m app.main       # TUI 仪表盘
```

> Debian/Ubuntu 的**系统 Python** 默认在 PEP 668 保护下，直接 `pip install` 会报
> `externally-managed-environment`——此时 `run.sh` 的自动装依赖也会失败，
> 按上表建 venv 手动装好后再运行脚本（此时依赖已满足，脚本会直接启动）。

### 5. 首次运行之后

- `config.json` 首次启动自动生成（完整字段含义见下文"配置"节）；
- API key 自动发现：装了 ZCode / OpenCode 并登录过即可自动读到，无需手动填；
  手动配置见"数据来源"节的 key 发现链（环境变量 → ZCode 配置 → OpenCode auth.json）。
- 60 秒轮询即刻开始；想换套餐用小部件右键"TUI 仪表盘/切换套餐"。

## 桌面小部件

无边框悬浮窗，默认置顶半透明：

- **标题行**：`DaiPulse · 当前套餐名`（产品名 11pt 加粗、套餐名 8pt 加粗白色小一号，中间 3px 小圆点分隔；切套餐自动跟随；窗口过窄时套餐名截断或隐去）+ 右侧"更新 HH:MM"
- **左键拖动**：移动位置
- **右下角拖拽**：调整大小（280×200 起，松开自动保存到 config.json）
- **右键菜单**：刷新 / 切换套餐（子菜单逐项直选，当前项打点，未接额度接口的套餐标注"额度页待接入"）/ 打开 TUI 仪表盘 / 置顶 / 隐藏 / 退出
- **隐藏与托盘**（仅 Windows）：右键"隐藏"把部件收起（隐藏期间额度轮询照常），系统托盘常驻小图标（**绿/黄/红圆点 + 白色心率线**）——左键点击显示/隐藏切换，右键弹出部件同款菜单；图标颜色即最紧急窗口的状态（绿正常 / 黄 ≤40% / 红 ≤15% 或限流 / 灰无数据；双池窗口两池状态一致才随该状态着色，不一致用中性蓝——如 Antigravity 的 Gem/C/G 一绿一红时不再放大成整页告急，灰池参与一致判定），悬停 tooltip 显示"剩 X%（窗口名）"；退出时图标自动移除
- **显示内容**：每条额度两行——上行是名称 + 剩余 %（Start Plan 分模型窗口还带剩余 token 数，如 `剩余 100%（3亿）`），下行是进度条 + 行内灰色**重置倒计时**（grant 额度显示"到期"）；剩余 ≤15% 或已限流时条形变红，已过期置灰。多池窗口（Antigravity 双池）按窗口合并为一行：剩余列逐池分色连排（如 `剩余69%/0%`——Gem 69% 绿 / C/G 0% 红，与各池分条同色；"剩余"前缀只在两池状态一致时随该状态着色，混合状态保持中性白），行下紧排两条池用量分条（各带池名标签、**轨道全部行等长**、倒计时留位按最宽统一预留）；两池重置线分叉时**逐池倒计时**各画一条（同线时共用一条），底部信息栏倒计时仍取最早到期池。Start Plan 的多模型额度按模型逐条分行显示（如 GLM-5.3 / GLM-5.3-Flash 各一行）；ChatGPT Plus 套餐下额度行下方附一行弱化的**月度订阅到期**注记（`Plus 订阅 YYYY-MM-DD HH:MM 到期（剩 N 天）`，出自 auth.json 订阅 claim）
- **底部信息栏**：左侧为 7 天用量摘要（如 `glm-5.3 123 次 +2 模型（7天）`——次数为各模型请求数之和，只见用量最大那个模型名，其余模型计入 `+N 模型`，逐个明细看 TUI 模型页；超宽自动截断省略；套餐为 chatgpt-plus 时统计 `rate_limits.plan_type=plus` 或模型带 `codex/` 路由前缀（网关代跑，如 magpie）的 Codex 模型、opencode-go 时统计其余沿用 `session_meta.model_provider` 的 Codex 模型和 daiRH / DSH 走 zen/go 网关的调用；缺少归属标记的旧 Codex 会话沿用 opencode-go；DSH 的调用按其配置归入对应套餐摘要），右下角为最紧急窗口的重置倒计时
- 文字尺寸按系统 DPI 缩放自适应排版（高缩放比例下三窗口套餐建议把窗口拉高一些）
- 60 秒自动刷新；异常会写入 `data/widget_error.log`

## TUI 仪表盘

四个标签页：**额度**（默认）/ **模型** / **历史** / **设置**

| 按键 | 作用 |
|---|---|
| `1` `2` `3` `4` | 模型页时间范围：今天 / 7天 / 30天 / 全部 |
| `s` | 循环切换套餐（设置页下拉可逐项直选） |
| `r` | 手动刷新 |
| `t` | 测试连接（设置页） |
| `q` | 退出 |

- **额度页**：每窗口一张卡片（进度条 + 已用/剩余百分比 + 重置倒计时）；多池窗口剩余列逐池分色（`剩余 72%/0%`，Gem 绿 / C/G 红；"剩余"前缀两池同状态时随该状态着色、混合保持弱化），两池重置线分叉时逐池倒计时跟在各自分条后（相同则单列一条），已限流标注内联到剩余行；Start Plan 的多模型 token 池各显示一张卡片并附剩余 token 数（如"剩 3亿"）；剩余 ≤15% 或已限流时红色警示
- **模型页**：模型 × 请求数 / 输入 / 缓存读 / 缓存写 / 输出 / 推理 tokens / 估算花费（USD，无单价表价目的模型显示 `—`）。每行带数据源后缀（`·zcode` = ZCode 本地库 / `·opencode` = OpenCode CLI 本地库 / `·codex` = Codex 本地 rollout / `·daiRH` = daiRH 直连账本 / `·dsh` = DeepSeek Harness 本地记录 / `·workbuddy` = WorkBuddy/CodeBuddy 本地转录 / `·antigravity` = Antigravity 本地会话库），同名模型跨源时一眼可分（如 `glm-5.3-flash ·zcode` 与 `glm-5.3-flash ·daiRH`）；**同数据源内不同 provider 合并为一行**——同一调用方同一计费方（如 ZCode 直连调用与经 magpie 网关路由的 `opencode-go/*` 行合计为一条 glm-5.3-flash）。**Codex CLI / 桌面端的 `·codex` 行按模型归属分套餐**：该模型的 `rate_limits.plan_type=plus` 时优先归 ChatGPT Plus；`plan_type` 缺失（网关代写 rollout，如 magpie 本地网关全 null 占位）时按模型路由前缀兜底——`codex/` 前缀（网关的 ChatGPT Codex 后端，如 `codex/gpt-6.3-astra`）同样归 ChatGPT Plus 并剥前缀与直连同名行合并；否则按 `session_meta.model_provider` 归类（`opencode-go` 留在 OpenCode Go），缺少标记的旧会话也沿用 OpenCode Go。这样同一 rollout 中不同套餐的模型可以分开。都解析自 `~/.codex/sessions` 本地 rollout，跑过 Codex 会话的机器才有数据。**DSH 行按 provider 归套餐**：DSH 默认直连 `deepseek-account`（只归"DeepSeek 平台"套餐页）；把 DSH 配置成指向 zen/go 网关的自定义 provider 时则归 opencode-go。**`·workbuddy` 行按 provider 归套餐**：解析 `~/.workbuddy/projects`（含 `~/.codebuddy/projects`）的本地会话转录，装了客户端并跑过会话的机器才有数据——直连调用 provider 固定 `workbuddy`（积分计费，归 WorkBuddy 套餐）；经 magpie 路由的调用转录里记的是路由模型名（如 `opencode-go/deepseek-v4.1-flash`），按前缀重归属到对应套餐页并与直连同名行分开计（function_call 行模型名只在 `providerData.model` 上，`message.model` 为空）。**`·antigravity` 行只归 Antigravity 套餐**：解析 `~/.gemini/antigravity/conversations/<会话 id>.db` 本地会话库（每会话一库，计费真值在 `gen_metadata.data` 的 protobuf GeneratorMetadata——`chatModel.retryInfos[].usage` 权威计量，每个重试是一次独立调用；时间借 `steps.metadata` 的 createdAt，生成 blob 自身不带时间；字段号对照 metrik 真库核对），跑过 Antigravity 会话的机器才有数据；`inputTokens` 已是未缓存口径、`outputTokens = thinking + response`，占位符模型名映射真名。**magpie 类多后端网关行按模型前缀重归属**（`app/backend_route.py`）：各 agent（ZCode / daiRH / DSH / OpenCode CLI / Codex rollout / VS Code / WorkBuddy）经网关跑的调用在本地账本里 provider 记的是网关 id，按模型 id 前缀路由到真实计费方并剥前缀与直连同名行合并——`opencode-go/*` 归 OpenCode Go、`deepseek/*` 归 DeepSeek 平台、`workbuddy/*` 归 WorkBuddy（网关目录把 WorkBuddy 原生模型也挂了出来，其他 agent 经网关调用消耗 WorkBuddy 积分）；`codex/*` 的 rollout 行归 ChatGPT Plus（`rate_limits.plan_type=plus` 标记优先；ZCode 侧 gpt 行不路由，rollout 是 Plus 页唯一账本，防双计）
- **历史页**：剩余 % 随时间 sparkline（App 运行期间按轮询周期记录）

## 平台支持

| 平台 | 状态 | 启动 | 说明 |
|---|---|---|---|
| **Windows** | ✅ 完整 | 双击 `run.bat` | pythonw 静默启动、置顶无边框、「打开 TUI」新开控制台窗口；**托盘隐藏/召回**（右下角状态圆点 + 左键呼出） |
| **Linux** | ✅ 可用（X11） | `./run.sh` | 需 `python3-tk`（Debian: `sudo apt install python3-tk`；conda 自带）；「打开 TUI」自动探测 gnome-terminal/konsole/xterm 等；**Wayland 下置顶/无边框受合成器限制可能无效**；隐藏/托盘不可用（右键菜单「隐藏」保持禁用，一切功能照常） |
| **macOS** | ✅ 可用 | `./run.sh` | conda 自带 tkinter；无边框窗口不接受键盘输入（仅鼠标操作，不影响使用）；Dock 会显示 Python 图标；「打开 TUI」通过 Terminal.app；隐藏/托盘不可用（右键菜单「隐藏」保持禁用，一切功能照常） |

数据层（额度端点、本地用量解析、SQLite）三平台行为一致：ZCode `~/.zcode/cli/db/db.sqlite` 与 OpenCode `~/.local/share/opencode/opencode.db` 均为 XDG 标准路径。Windows 专属代码（DPI、新控制台、系统托盘）都有平台分支或异常保护，不影响其它平台。

## 订阅套餐切换

- 小部件右键「切换套餐」子菜单逐项直选，或 TUI 按 `s` 循环、设置页下拉选择
- 当前已实现：
  - **ChatGPT Plus**（Codex 侧，两条线自动择路——**实时线**：拉起本地 codex app-server（stdio JSON-RPC `account/rateLimits/read`，2026-12-19 真机验证）问一次拿实时窗口——Codex 自行向后端拉取，与扩展界面"5 小时剩 89%/每周剩 95%"同源同值，凭据全程 codex 自理、本工具不经手；**本地线兜底**：`~/.codex/sessions` rollout 的 `rate_limits`——primary 300 分钟 = 5 小时、secondary 10080 分钟 = 每周，跨全部 rollout 文件取"带真实窗口的最新事件"（会话会被续写，文件 mtime 序 ≠ 事件时间序；mtime 早于当前最优事件时间的文件提前剪枝）。模型页按单个模型的限额类型拆分 `·codex` 行。额度页状态行附**月度订阅到期日**（出自 `~/.codex/auth.json` id_token 的订阅 claim，纯本地；Codex 运行时自动续签保持最新）。**Codex Desktop 兼容**（2026-12-19 真机）：Desktop（0.179.0-alpha.5.1）把 rollout 的 rate_limits 写成全 null 占位且各状态库/日志均无数值缓存——实时线在此场景是唯一新鲜源；app-server 不可用时停在最近一次带真实窗口的事件上并如实标延迟）
  - **Antigravity**（Google 订阅，套餐第二位，2026-12-24 真机接入）：本地语言服务器 RPC `RetrieveUserQuotaSummary`。桌面端（Electron + Go 语言服务器）的额度真值由 LS 实时向 Google 后端拉取、**本地不落任何配额数据**，监测器经 `~/.gemini/antigravity/daemon/hub_*.json`（LS 每次启动重写，含端口 + CSRF）发现本地 LS 并直接询问（127.0.0.1 + `X-Codeium-Csrf-Token` 头）——Google 凭据全程由 LS 持有、本工具零凭据经手（流量等价于在 Antigravity 里打开一次 Models & Usage 页）。**Gemini 池 + Claude/GPT 第三方池**（`3p-*`）按窗口合并为 5 小时 / 每周两行：剩余列逐池分色"剩余G%/3P%"（与各池分条同色；"剩余"前缀两池同状态才随色、混合保持中性），行下逐池画**等长**分条并**逐池倒计时**（重置线分叉时各池一条，同线共用一条；小部件/TUI 同规则）——两池重置时间线可能分叉（模型重置后实测 5 小时窗差 3 小时、每周窗差 5 天），底部信息栏/托盘的紧急倒计时取最早到期池；池名用等长简写 **Gem / C/G** 且条形起点按最宽标签对齐；单池缺失时自动退化为普通单条窗口。**前提：Antigravity 桌面端在运行**——没开时无数据源（显示"未运行"），LS 连后端网络波动时显示"暂时取不到额度"等下一轮自动重试。**全局代理模式下若持续显示"暂时取不到额度"**（重开无效）：实测是 Google 额度后端按**出口链路**拒绝带凭据的额度请求——同一分钟内无凭据请求经同一代理到同一端点仍是 401 正常应答，带凭据的却 502；切**规则模式**（googleapis 走分流链路）或换全局节点即恢复，LS 与官方界面同步恢复；分模型统计不受影响（本地账本，与桌面端运行无关）。**分模型用量已接入**（2026-12-28）：解析 `~/.gemini/antigravity/conversations/<会话 id>.db` 本地会话库的 protobuf GeneratorMetadata（`chatModel.retryInfos[].usage` 权威计量，时间借 `steps.metadata` 的 createdAt；字段号对照 metrik 真库核对）——本地离线解析、与桌面端是否在运行无关；模型页见 `gemini-4-helium` / `gemini-4-neon` 等 `·antigravity` 行
  - **OpenCode Go**（官方 `/usage` 端点）
  - **智谱 GLM**（三页合一，保留原 `zcode-start-plan` id 以延续历史）：Start Plan 免费 token（如 "ZCode Weekend Build" 这类一次性发放额度，详见下一节）+ GLM/Z.ai Coding Plan 的**模型页用量**（额度接口待接入；前缀 `*coding-plan` 已并入本页过滤）；ChatGPT Plus / Antigravity / OpenCode Go 之后第四位
  - **DeepSeek 平台**（余额 = 充值主钱包 + 赠币钱包，按用付款无窗口；凭据自动取自 DSH 登录态，详见「DSH 数据源与 DeepSeek 平台余额」节）
  - **WorkBuddy（腾讯 CodeBuddy）**（免装客户端监测积分：`get-user-resource-summary` 出总余额与 CreditGroups 分组（真机五组：基础/赠送/购买/奖励/模型专属，**全 0 组自动隐藏**，标签用官方 `Name`），`get-user-resource-free/paid-packages` 出各包的 `CycleEndTime` 到期——**只计存活包**（已耗尽死包 Status=3/剩余 0 的 CycleEndTime 最近，会把"最早到期"拖到明天），分组归属按"显式字段→PackageCode→关键词→单包数值与分组一致→唯一未认领的非零分组收残余存活包"多级判定（防"体验版"/无 grantReason 的签到包这类猜不中的条目到期缺失），积分卡按分组拆分；凭据可同时配置、自动择路——① 运行 `python -m app.workbuddy_client --login`（或双击 `login_workbuddy.bat`）写入 `workbuddy_refresh_token`（约半年一换，accessToken 自动续期）；② `workbuddy_cookie`（浏览器抓包整段 cURL 粘入，或一键抓取）。refreshToken 线被额度端点拒绝或续期失败时**自动降级** Cookie 线，无需手动切换；`TotalDosage` 是累计消耗不作余额展示，取不到数据报明确错误不写零值。**模型页分模型用量**由 `~/.workbuddy/projects` 本地转录统计（装了客户端并跑过会话的机器才有）：直连行归本套餐，经 magpie 路由的行（`opencode-go/*` 等前缀）已在 reader 内按前缀重归属到对应套餐页）
- 预留槽位：**Kimi 会员**（倒数第二）——额度接口待接入（切过去会提示）；此前独立的 GLM Coding Plan / Z.ai Coding Plan 两页已并入"智谱 GLM"一页
  - **本地部署**（最后一位）：自建/非订阅端点（实验室 vLLM/Ollama、本地 mock 等）单列一页——不消耗订阅额度，无额度窗口；不渲染灰字说明而改为**累计统计视图**：TUI 为累计 token/调用次数 + Top5 模型条形排行（调用次数占比，行标次数），小部件正文额外画**按调用次数占比的模型饼图**（Top5+其他、图例带占比与次数；数据均出自 daiRH `base_url` 端点判定的 `local` 桶，零网络；托盘/小图标用中性蓝表示"无告警语义"而非灰的"数据不可用"）；模型页统计 `local` 桶行（见「daiRH 数据源」节）
- 接入新套餐：在 `app/plans.py` 的 `PLAN_DEFS` 注册 + `QUOTA_FETCHERS` 实现对应 fetcher 即可

### WorkBuddy 凭据获取（免装客户端）

**推荐：一条命令**（任一台有 Python + 浏览器的机器都行，与是否安装 WorkBuddy 无关）。Windows 双击项目根目录的 **`login_workbuddy.bat`**（与 run.bat 同层，Python 自动探测、跑完窗口不关闭），或命令行：

```bash
python -m app.workbuddy_client --login
```

自动完成：打开授权链接 → 等扫码（5 分钟内，每 5 秒轮询）→ 校验 refreshToken 续期（服务端若轮换则采用最新值）→ 写入 `config.json`（uid 自动补齐）→ 立即试拉一次积分对账。refreshToken 约半年有效，期间 accessToken 由监测器自动续期（内存缓存），无需人工干预；过期/被轮换时额度页明确报错提示重新扫码，不显示假零值。

**手动三步 curl**（想看清每一步、或临时没有 Python 环境时用；⚠️ `authUrl` 里的 `\u0026` 是 JSON 转义的 `&`，照抄原文会缺 state 参数、登录页报"登录链接不完整"——替换回 `&` 再打开，state 有时效，报错就重新发起第①步）：

```bash
# ① 发起授权（响应里拿 state 和 authUrl）
curl -s -X POST "https://copilot.tencent.com/v2/plugin/auth/state?platform=workbuddy" \
  -H "Content-Type: application/json" -H "X-Domain: www.codebuddy.cn" \
  -H "X-Custom-Channel-Id: unknown" \
  -H "X-No-Authorization: true" -H "X-No-User-Id: true" \
  -H "X-No-Enterprise-Id: true" -H "X-No-Department-Info: true" -d '{}'

# ② 浏览器打开 authUrl 扫码登录，然后轮询（每 5 秒，5 分钟内；未扫码时返回 code=11217）
STATE=<第①步的state>
while :; do
  R=$(curl -s "https://copilot.tencent.com/v2/plugin/auth/token?state=$STATE" \
      -H "X-Domain: www.codebuddy.cn" -H "X-No-Authorization: true" \
      -H "X-No-User-Id: true" -H "X-No-Enterprise-Id: true" \
      -H "X-No-Department-Info: true")
  case "$R" in *refreshToken*) echo "$R"; break;; *) echo "等待扫码…"; sleep 5;; esac
done

# ③ refreshToken 填进 config.json：
#   "workbuddy_refresh_token": "<refreshToken>"   （workbuddy_uid 可不填，自动补齐）
```

- Cookie 备用线（**同样一键**）：双击 `login_workbuddy_cookie.bat`（或 `python -m app.workbuddy_client --login-cookie`）——弹出内置浏览器窗口，在窗口内登录后自动按域抓取官网 Cookie（只发 workbuddy 域的键、带浏览器 UA，中转域同名键不误收）写入 `workbuddy_cookie`（首次运行自动安装 pywebview，用系统自带 WebView2，不下载浏览器）。手动等价：F12 → Network 任一请求 Copy as cURL → 整段粘进 `workbuddy_cookie`。session 有效期由服务端定，过期重跑本命令即可。refreshToken 线被拒/续期失败时自动启用本线；只配 Cookie 也能独立工作。

## 智谱 GLM（Start Plan 免费 token）追踪原理

额度页对应套餐「智谱 GLM」（三页合一：Start Plan 额度 + GLM/Z.ai Coding Plan 模型行；保留原 `zcode-start-plan` id 以延续历史数据）。Start Plan 不是"5 小时/周/月"三窗口，而是**一次性发放的 token 额度**（带到期时间）。余额接口按模型分桶返回（每个模型一个独立 token 池），额度页按模型逐条显示卡片（单池时聚合为一张"总额度 + 到期倒计时"卡片），历史页也是独立的剩余 % 曲线。

数据获取同样零侵入，按优先级：

1. **ZCode 桌面端本地日志**（主路径）：桌面客户端的 `[usage-stats]` 模块每约 2 分钟请求一次 `zcode-plan/billing/balance` 余额接口，并把完整响应写入 `~/.zcode/v2/logs/<日期>.log`。本工具解析其中最新一条，拿到与 ZCode 界面同源的 `total/used/remaining units` 与到期时间。**只要 ZCode 桌面端在运行，数据就会自动保持新鲜，无需任何配置。**
2. **直接请求余额接口**（兜底，日志缺失时）：用 ZCode 本地配置里的 JWT 调 `https://zcode.z.ai/api/v1/zcode-plan/billing/balance`。注意该接口目前对非桌面端请求返回参数错误，属尽力而为的备用路径；也可在 config.json 的 `zcode_token` 手动填入有效 JWT。

模型页统计自动按"智谱 GLM"的 provider 过滤——Start Plan 免费池（`*start-plan` 运行时形态，动态发现）+ GLM/Z.ai Coding Plan 行（`*coding-plan`），GLM-5.3-Flash 的每次调用明细都在里面。

## 数据来源（零侵入原理）

1. **三窗口额度**：`GET https://opencode.ai/zen/go/v1/usage`（官方用法，`Authorization: Bearer <key>`），60 秒轮询。`percent` 为官方返回的已用比例。
2. **Start Plan 额度**：见上一节（ZCode 本地日志解析为主）。
3. **分模型统计**：只读解析本机 ZCode 数据库 `~/.zcode/cli/db/db.sqlite` 的 `model_usage` 表（每次请求一行）、OpenCode CLI 的 `~/.local/share/opencode/opencode.db`（1.x 主表 `message` / 2.x 主表 `session_message`，自动适配），以及 Codex CLI 的 `~/.codex/sessions/**/rollout-*.jsonl`（`token_usage_record` 每请求一条；老版本回退到 `token_count` 事件做差，模型取最近的 `turn_context`；ChatGPT Plus 套餐的额度窗口同样出自该文件的 `rate_limits` 记录）。
4. **API key 自动发现**（设置页可覆盖）：环境变量 `OPENCODE_GO_API_KEY` → ZCode `~/.zcode/v2/provider_config.json`（`opencode-go-*` provider）→ OpenCode `auth.json`。
5. **daiRH 直连调用**（可选，作者自研包）：账本机制与使用声明见下文「daiRH 数据源」节。
6. **DSH 会话记录**（可选，DeepSeek Harness）：事件日志 + 会话投影双路只读解析，机制与使用声明见下文「DSH 数据源与 DeepSeek 平台余额」节。

默认只统计 **OpenCode Go 相关 provider**（自动发现：`opencode-go-chat/messages/responses` + `v2/config.json` 中 baseURL 指向 `opencode.ai/zen/go` 的自定义 provider）。设置页 provider 过滤填 `*` 可计入全部（含智谱/Z.ai 自家套餐的调用）。

## daiRH 数据源（作者自研包，可选）

`·daiRH` 来源行对应本工具作者的另一个自研项目 **[daiRH](https://github.com/GISerDaiShaoqing/daiRH)**——它把一个**能读写文件、运行代码、查文档的对话式编程 Agent 直接装进 RStudio 的 Viewer 面板**（面板 / CLI / 子代理 / 会话起标题 / 压缩总结器多 agent 场景，每笔模型请求经单一漏斗逐笔落账、token 按模型归一）。接入它之后，DaiPulse 的特色——**多 agent 的分模型统计与计费**（ZCode / OpenCode CLI / Codex / daiRH 四源同账本）——把 R 生态也纳入同一张表：`·daiRH` 行进模型页、算估算花费，与其余来源同一口径。

使用声明（设计上都比较克制）：

- **非必要组件**：不安装 daiRH 完全不影响 DaiPulse——额度页与其余三个本地数据源照常工作；装了 daiRH 则免费多得一层分模型明细。
- **账本路径可能被自定义**：默认在 `R_user_dir("daiRH","data")/usage/usage.jsonl`（Windows 实测为 `%APPDATA%\R\data\R\daiRH\usage\usage.jsonl`），但 daiRH 支持 `options(daiRH.usage_dir=)` 把目录改到别处——改过之后 DaiPulse 的默认候选路径就读不到了，需把实际路径追加进 `app/config.py` 的 `DAIRH_USAGE_CANDIDATES`。
- **记账可关、内容克制**：环境变量 `DAIRH_USAGE_LOG=0` 整体关闭 daiRH 记账；账本每行只记 token 数与模型名，不含对话内容；失败请求网关不计费、daiRH 也不落账。
- **按端点归属**：账本行带 `base_url` 时按端点判定计费方——已知网关域名（opencode.ai 等）归 OpenCode Go；**自建/非订阅端点（实验室 vLLM/Ollama、127.0.0.1 mock 等）归 `local` 桶**，不消耗任何订阅额度、不进各套餐页（模型页 provider 过滤填 `*` 可见）；无 `base_url` 的旧行维持缺省（早期记录全部出自 zen/go 网关期）。模型前缀路由（magpie 目录）优先于端点判定。

## DSH 数据源与 DeepSeek 平台余额（可选）

[DeepSeek Harness（DSH）](https://github.com/deepseek-ai/deepseek-harness) 是 DeepSeek 官方的 agent harness（"everything is a plugin"，桌面版为 Electron 应用）。装过并在其中登录过 DeepSeek 账户，DaiPulse 即零配置多得两样东西：

**① 分模型用量（`·dsh` 后缀行，第 5 数据源）**——只读解析 DSH 的两份本地记录，同一会话两处都有时事件日志优先、投影兜底，按会话 id 防双计：

- **事件日志** `<DSH_HOME>/sessions/--<工作区>--/<会话 id>/session[.vN].jsonl[.zstd]`（逐请求粒度，`assistant/message` / `assistant/attempt` / `compaction/summary` 三类计费事件；每代只取最高版本防重放双计、fork 前缀剔除）。读取方式参考了 metrik 的 `dsh.rs` 适配器；`.zstd` 解压可选（Python ≥3.14 标准库或第三方 `zstandard` 包，都没有则跳过并提示，投影路径不受影响）。
- **会话投影** `<DSH_HOME>/storages/session_projcache/sessions/session-*.json`（桌面版全量覆盖、刷新及时）：`tokenUsage.totals` 为会话 lifetime 累计，模型归属取 `modelSelection.lastUsed`，时间取 `lastPromptAt`（会话级粒度，跨界会话整段计入最近时间段）。

只记 token 与模型名，不落对话内容；`DSH_HOME` 环境变量重定向过数据目录时需自行适配 `app/config.py` 的 `dsh_home()`。

**② DeepSeek 平台套餐（余额卡）**——DSH 登录后把平台账户 grant 存在 `~/.dsh/.credentials.yaml`，DaiPulse 复用它调官方账户端点 `GET platform.deepseek.com/api/v0/users/get_user_summary`（DSH 内部协议头 `x-dsh-auth-token`），额度页显示充值主钱包与赠币钱包余额（含累计消费），历史页记录余额曲线。**注意：余额是联网查询，与本节全离线的分模型统计（①）不同**——凭据只在内存中随请求头发给 DeepSeek 官方服务器，不落盘、不写日志、不发任何第三方；token 失效时在 DSH 里重新登录即可。

- **非必要组件**：不装 DSH 完全不影响 DaiPulse——额度页与其余数据源照常工作。
- **归套餐语义**：DSH 默认直连 `deepseek-account`，其用量只出现在"DeepSeek 平台"套餐页；把 DSH 配置成指向 zen/go 网关的自定义 provider 时归 opencode-go。
- **计价**：DSH 的 `deepseek-flash` 即 deepseek-v4.1-flash（同一模型的平台展示名），估算花费按价目表同一行计。

## 配置（config.json，首次保存自动生成）

| 字段 | 默认 | 说明 |
|---|---|---|
| `api_key` | 空 | 覆盖自动发现的 OpenCode Go key |
| `zcode_token` | 空 | 覆盖自动发现的 ZCode JWT（仅 Start Plan 日志缺失时的 API 兜底路径使用，一般无需填写） |
| `poll_interval` | 60 | 额度轮询间隔（秒） |
| `refresh_interval` | 30 | TUI 刷新间隔（秒） |
| `provider_filter` | 空 | 空=当前套餐默认；`*`=全部；其它=provider 前缀 |
| `active_plan` | opencode-go | 当前套餐 |
| `codex_app_server_cmd` | 空 | 覆盖自动发现的 codex 二进制（ChatGPT Plus 实时额度线用；空=自动找 VS Code 扩展/npm/PATH 里的 codex） |
| `background_image` | 空 | 小部件背景图路径（填本地图片路径启用换肤；不含于仓库） |
| `background_dim` | 0.35 | 小部件背景压暗程度 0-1 |
| `widget_width/height` | 340/210 | 小部件尺寸（px，拖右下角可调，自动保存） |
| `widget_opacity` | 0.92 | 小部件整体不透明度 0-1 |
| `widget_topmost` | true | 小部件置顶 |

## 项目结构

```
app/
  main.py        # TUI 主入口（4 标签页、定时刷新）
  widget.py      # 桌面悬浮小部件（tkinter）
  config.py      # 配置 + key/provider 自动发现
  zen_client.py  # OpenCode Go 官方 /usage 端点客户端
  zcode_client.py# ZCode Start Plan 额度（本地日志解析 + 余额接口兜底）
  deepseek_client.py# DeepSeek 平台余额（DSH 凭据复用，官方账户端点）
  workbuddy_client.py# WorkBuddy 积分（扫码 OAuth refreshToken 主线 / Cookie 备用，--login 一键凭据）
  tray.py        # Windows 托盘图标（隐藏召回 + 额度状态心率圆点）
  pricing.py     # 单价表（app/prices.json 可覆盖内置价格）
  plans.py       # 订阅套餐注册表（扩展新套餐的接入点）
  store.py       # 额度快照 SQLite（唯一写入点）
  readers/       # 只读解析 zcode db.sqlite / opencode.db / codex rollout / daiRH 账本 / DSH 记录
                 # （dbread.py = SQLite 只读直读层：ro 直连 + 同事务多读 + 零文件复制）
  ui/            # TUI 四个标签页
run.bat / run.sh / install.bat / install.sh / login_workbuddy.bat / login_workbuddy_cookie.bat / requirements.txt / README.md
tests/          # 资源管理回归测试（python tests/test_resource_mgmt.py 直跑）
tools/          # cleanup_ocgo_temp.py：历史 ocgo_* 临时残留清理（默认 dry-run）
```

## 常见问题

- **额度报 401**：key 失效，去 https://opencode.ai/auth 控制台获取新 key 填入 TUI 设置页
- **Start Plan 额度显示"未找到数据"**：先运行一次 ZCode 桌面端（它会自动拉取余额并写入本地日志，约 2 分钟内本工具即可读到）；确认 `~/.zcode/v2/logs/` 下有当天日志
- **Start Plan 已到期**：到期后额度卡会置灰并显示"已到期（X天前）"；若桌面端此后不再上报余额，该套餐会回到"未找到数据"状态，属正常现象
- **模型页没数据**：确认 ZCode 的 `~/.zcode/cli/db/db.sqlite` 存在；检查 provider 过滤设置
- **模型页没有 daiRH 行**：确认 daiRH 记账开启（环境变量 `DAIRH_USAGE_LOG` 未设为 0）且 `%APPDATA%\R\data\R\daiRH\usage\usage.jsonl` 存在（用过一次 daiRH 即有）；失败请求网关不计费、daiRH 也不落账，不显示属正常
- **模型页没有 DSH（·dsh）行**：确认装了 DeepSeek Harness 并在里面跑过会话；`~/.dsh/storages/session_projcache/sessions/` 下有非零 token 的会话投影或 `~/.dsh/sessions/` 下有事件日志；`.zstd` 事件日志需要 Python ≥3.14 或 `pip install zstandard`（缺包时只跳过该文件并提示，投影路径不受影响）；DSH 直连 deepseek-account 的行只在"DeepSeek 平台"套餐页显示，opencode-go 页看不到属正常
- **DeepSeek 套餐报"未找到 DSH 平台凭据"**：先在 DeepSeek Harness 里登录账户（`~/.dsh/.credentials.yaml` 有 `deepseek-account-platform/default` 的 grant token 即可自动发现）；报"凭据失效"则在 DSH 重新登录一次
- **模型页没有 Codex 行**：确认 `~/.codex/sessions/` 下有 rollout 会话文件；`rate_limits.plan_type=plus` 或模型带 `codex/` 路由前缀的查看 chatgpt-plus 套餐，其余按 `session_meta.model_provider` 查看（旧会话缺标记时归 opencode-go）；provider 过滤需匹配对应值（行带 `·codex` 标记）
- **ChatGPT Plus 额度页报"未找到 Codex 会话的额度记录"**：rollout 里没有带 `rate_limits` 的 `token_count` 事件——老版本 Codex CLI 不写该结构，升级 Codex 后跑一次会话即可；额度数字是最近一次会话时点的快照，与 Codex 内 `/status` 可能略有滞后，UI 会按数据时点标注"数据有延迟"
- **TUI 渲染乱码**：换 Windows Terminal 运行
- **估算花费与官方不同**：单价取自 OpenCode Go 官方文档（`app/pricing.py` 内置，核对于 2026-10-30）；分档模型按低档价、DeepSeek 按谷段价估算，官方价目变动时可在 `app/prices.json` 覆盖修正
- **小部件没弹出来**：看 `data/widget_error.log`
- **Python 未被找到**：`run.bat` 顶部设 `PYTHON_PATH` 指向你的 python.exe

---

## 作者

Shaoqing Dai · [ORCID 0000-0003-0858-4728](https://orcid.org/0000-0003-0858-4728) · [主页](https://gisersqdai.top/mycv/) · [GitHub](https://github.com/GISerDaiShaoqing)
