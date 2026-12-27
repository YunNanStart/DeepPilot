# Freefall 大脑 + Rust 实时 Windows 肢体 + FastLane：本地免费模型与实时语音极速操控设计文档（v3）

- **日期**：2026-12-26 初稿；2026-12-27 v2 源码对齐修订；**2026-12-27 v3 本地免费模型与语音实时化转向定稿**
- **状态**：v3 定稿并已获人类伙伴授权直接实现与真机全量实测（人类伙伴明确指令：不再询问、一切以速度为准、模型用本地免费 `local-relay` 的 Kimi/DeepSeek Flash 不用 GPT、语音必须边说话边实时操控、完成后由 AI 本人跑全部真实测试）
- **工作区**：`D:\Users\liufu\Desktop\xm`（当前不是 git 仓库，本文以 UTF-8 保存在 `docs/superpowers/specs/` 下，不做 git commit）
- **批准后将创建的代码工程位置**：`D:\Users\liufu\Desktop\xm\skydive-fusion`
- **上游基线与许可证**：
  - `walidboulanouar/freefall` @ `855d3eeb535fd69f07bb223c2dac695e5e71addf`（v0.3.1，MIT）——外层仓库与主大脑。
  - `Lenfaa/sayhand` @ `b3b1a5b40f056e06873fd52cc32d33f66c32c4c8`（MIT）——Windows 感官、指针微租用、WebRTC Live、增量动作解析与快速执行器来源。
  - 参考实现（借鉴工程模式或局部代码，保留归属）：`lymvista/DeskDive`（可信本地确认、UIA Job Object 监督、display affinity 像素验证、状态处置枚举与幂等）、Freefall `point/dexter.py` / Dexter-1（后续可选远程 GPU 运动通道）。
- **配套调研底稿**：`D:\Users\liufu\Desktop\xm\SKYDIVE_LIKE_DESIGN_RESEARCH.md`（详细代码行号证据、模型基准与官方文档出处）。

---

## 1. 意图与为什么（Intent & Why）

### 1.1 一句话意图

做一台 Windows 上的实时桌面伙伴：用户可以像跟旁边的人说话一样，**边说它边做、做的时候它继续看屏幕、说错了立刻改口**；大脑使用人类伙伴本机免费通道（`local-relay` / `wb_proxy` 上的 Kimi Flash / DeepSeek Flash 模型，**不用 GPT**），语音使用本机 CPU 免费流式识别（`sherpa-onnx`），通过“本地毫秒反射 + 流式行批量规划 + 双模型极速竞速”三层架构实现超快操控，并在不互相抢鼠标键盘的前提下并行推进多条任务线。

### 1.2 目标体验（三个具体用户故事）

1. **边说边做 + 同一句持续补充 + 改口**：
   用户说“帮我在浏览器搜一下天气……北京明天的”，前半句触发时打开浏览器、聚焦搜索框属于可逆准备；后半句“北京明天的”与前面属于**同一个 `utterance_id`**，始终更新同一个任务的完整目标文本（绝不拆成两个任务、绝不把残句“北京明天的”当新任务）。用户改口说“不对，查后天”，本地立刻冻结未执行队列并释放按键，模型通过同连接增量上下文或干净 lane fork 收到“新话 + 最新截图 + 已执行物理对账”，接着改去查后天。
2. **人机并行与后台多任务**：
   用户自己在前台记事本写文档；同时任务 A 在后台另一个进程的桌面应用里用 UIA `ValuePattern` 填表（不动光标、不抢前台、不因用户打字而暂停）；任务 B 在另一台 Windows VM worker 里找资料，遇到危险动作时**确认卡弹在操作者本机桌面**由用户点一下放行；任务 C 在 `waiting_screen` 中盯着一个软件加载，屏幕加载完成后无需用户开口自动唤醒继续下一步。某件任务弹确认卡时**不占任何执行资源锁**，其他任务照常并发运行。
3. **文字与语音混用**：
   语音进行中，用户在悬浮框输入精确文字补充（如 `"13寸"`）或打字改口：文字统一走与语音终态同一个 `submit_user_text` 入口。若当前恰有 1 个正处于 `waiting_user`/`waiting_screen`（模型在等输入/等条件）的任务，或文本带明确修订线索（“改成/换成/补充/不是”），则合并进该任务（新 `revision`）；否则创建新任务交由资源锁调度（能并行就并行，需要前台键鼠的在锁外排队，不乱打断正在执行的任务）。

### 1.3 为什么现有方案不够（已代码核实）

- **OpenAI 官方 Skydive** 用内部音视频直进 `GPT-6.1 Terra` 的多模态能力；公开 API `gpt-6.1-terra` 只收文本和图片，`gpt-live-1.2` 的视频轨道也不持续转给后端委派模型。因此必须采用“**持续音视频耳目 + 独立快视觉规划手 + 本地实时硬安全与多通道执行**”。
- **Freefall** 有顶级安全门（`_plan` 目标/blind/focus 装配、floor、`always_ask`、防二次发送 `_resend_verdict`、终端整行检查、确认序、gate 回滚）、多模型生态、Decider、隐私熔断和协议；但 Windows 客户端是预览（Rust 端拒 Drive、开始菜单只 dry-run、无 Live 麦克风客户端、后台组合键受限）、OpenAI 适配器漏传 `reasoning.effort`/`service_tier`、中文 partial 有 `len(text.split()) >= 4` bug，且旧 `Session` 共享 `s.cmd_id`、单 `job`、`live_turn` 全局锁与进程文件锁 `acting.lock` 使多个独立 Agent 并发不可能安全跑在旧结构上。
- **sayhand** 有优秀的 Windows 采集、指针微租用、毫秒级中断、WebRTC Live 静音看屏与流式 `steps` 增量执行；但确认主要靠提示词、无 UIA、单 `acting` 槽、预热走错成 HTTP quick 请求、无 `response.steer`，且在本机这类装有 ToDesk / GameViewer 虚拟显示适配器的环境存在 DXGI 打不开时无限重试、HUD 防入镜返回值忽略、`dwExtraInfo=0` 导致把所有注入输入当自己人的风险。

---

## 2. 决策归属

### 2.1 人类伙伴已明确拍板的决定

1. 做类似 Skydive 的实时语音操控：**必须实时语音操控、边说话边操控、随时插话改向，且速度要超级快，否则没有意义**。
2. 文本（能看图片的）视觉模型本身也要超快操控。
3. 需要并发能力。
4. 结合 `sayhand` 与 `freefall` 优势，且 **freefall 重要**。
5. 落地路线选定 **方案 A：Freefall 大脑 + 新 Rust Windows 实时客户端 + FastLane**。
6. **模型必须本地免费、不要使用 GPT**：使用本机 `http://127.0.0.1:18888/v1`（`local-relay`，本机 `wb_proxy` 进程）上的 Flash 系列模型，如 Kimi Flash（`kimi-k3.2-flash`）与 DeepSeek Flash（`deepseek-v4.1-flash`）这类模型。
7. **不要偷懒只对特殊场景特判就声称完成**：实现必须具备通用性，验收必须包含非固定数值/未见指令/真实语音声波测试。
8. **授权 AI 全程自主执行**：不再向人类提问，一切以速度为准；代码全部写完后由 AI 本人真实运行全部测试并给出真实结果。

### 2.2 本文代为拍板的工程与产品边界选择（人类审阅时可否决，其余交给 builder）

以下是为让方案闭合、安全、可排期所作的决定：

| 编号 | 决定内容 | 理由 |
|---|---|---|
| E1 | **Windows 10/11 x64 优先交付**；macOS 客户端沿用上游 Freefall，不在 V1 重写 | 人类环境与痛点都在 Windows |
| E2 | **不改写上游旧 `Session` 与 `/v1/session` 行为**；同一 Python 进程新增独立 `/fastlane/v1/session` 路由与 `FastSession`（并支持独立 FastLane `server.py` 监听器直接启动，二者共用同一 `FastLaneHub` 代码）；旧 `acting.lock` 通过 `ActuationBroker` 保留防自繁殖语义 | 保护上游测试；旧 `s.cmd_id` 共享状态不可用于并发；独立 FastLane 入口启动快、边界干净 |
| E3 | **代码仓库以 fork Freefall 为外层仓库**：新 Rust crate `clients/winlive`、Python 包 `src/freefall/fastlane/`、自有 schema `protocol/fastlane-protocol.v1.json`（不动 `freefall-protocol.v1.json`） | 直接复用上游安全代码与 Windows Rust 模块、合并更新干净 |
| E4 | **安全执行层直接继承上游基类 `brain.loop.Brain`**：每任务独立 `SessionView` 门面 + 任务级持久 `FastGate(WireGate)`，每微批新建轻量 `FastTaskBrain(Brain)` 壳并共享该 `gate`；置 `stops_on_refused_line=False`；安全打分 `decider=None` 走上游内置 `LocalDecider`（纯进程内关键词规则，微秒级零网络）并开启 `risk_fast_path=True` | 100% 保留上游 `_plan`/`_dispatch`/`_finalize`/floor/`always_ask`/防二次发送；同时避免每一步额外等一次模型打分把速度拖慢到秒级 |
| E5 | **语音统一为本机免费方案，不使用 OpenAI Live（`gpt-live-1.2`）**：默认 **本地流式 ASR（`sherpa-onnx==2.0.4` INT8 中英双语模型，CPU 运行，语音不出本机）常开边说话边识别**；**F8 PTT（按住说话）与悬浮框文字输入在 M2 核心交付**（不等后期）；语音播报可选 Windows 本地 SAPI（离线免费，带防扬声器自回声门控，默认关闭语音播报用屏幕卡片防自激） | 用户明确不要 GPT、要本地免费且语音实时极速；本地 ASR 零费用零网络传输，partial 毫秒级产生 |
| E6 | **模型后端统一为 OpenAI 兼容 HTTP SSE `/chat/completions` 纯文本行语法流**（默认 `base_url=http://127.0.0.1:18888/v1`，`httpx` 连接池复用上游已 pin 的 `httpx==0.29.0`）；**不使用 `tools` JSON 包裹**，模型直接输出 Freefall 行语法（`LineParser` 流式逐行解析 + 短别名预处理） | 实测纯文本行 2 步仅 11 token（JSON 工具格式要几十上百 token），首行更快、无工具回执配对包袱、兼容任何 OpenAI 兼容端点 |
| E7 | **改口与打断 100% 本地确定性处理，不使用 OpenAI `response.steer` 或 `previous_response_id` 服务端链**：取消在飞 HTTP SSE 连接 + `epoch`/`revision` 递增 + `plan_round_id` fence + 客户端 `min_valid_*` max 收敛取消 + 携带最新截图/元素表与 `commit_log` 已执行回执的自包含新请求 | `wb_proxy` 是 OpenAI Chat Completions 兼容代理，不支持 OpenAI Responses WSS；本地取消与自包含上下文零不确定性、零服务端缓存依赖 |
| E8 | **单机并发三通道**：`foreground`（前台键鼠/全局焦点，全目标单写者、可中断 lease）、`uia`（后台 UIA pattern，按 `(pid, pid_start)` 进程锁）、`window_msg`（受限 `PostMessage` 兜底，与 `uia` 共用进程锁）；**远程多 VM worker 并发在 M4 交付**；任意 JS/Shell 脚本通道不做 | 真实人机并行且不抢用户鼠标；V1 攻击面可控 |
| E9 | **本机只跑本地流式 ASR（INT8 `sherpa-onnx`）、VAD、即时规则与本地安全门**，不在本机 16GB 内存/Iris Xe 核显上跑大型本地 VLM | 硬件无 CUDA；模型走本机 `local-relay` 免费转发 |
| E10 | **密码字段一律不代打密码字符**（无论模型还是确认后都不代打）：客户端拒绝码固定 **`password_manual_only`**（避开 `secure_field` 前缀防上游确认重打分支），用户本人手输后可在安全门确认通过后代按 Return/点登录 | 密码明文永不进模型上下文与日志 |
| E11 | **确认走可信原生 UI + 执行机本地 400ms Agent HID 注入静默证明 + 8 键 canonical hash 票据单次消费**；远程 worker 优先弹操作者 `app` UI | 模型无法自己点确认，且不依赖跨机时钟 |
| E12 | **模型 API Key 自动从本机安全读取、绝不硬编码或打印**：优先级 `FASTLANE_MODEL_API_KEY` 环境变量 / 本地 `.env` → 只读解析本机 `wb_proxy` 运行目录 `accounts-readonly/settings.json` 的 `api_keys` 中 `key` 字段；`.env` 与本地缓存目录加入 `.gitignore` | 用户已在聊天给过 key，代码与仓库绝不落明文 key |
| E13 | **速度三层架构（核心）**：**L0 本地反射与中文即时宏（零 LLM，目标 p50 ≤50ms）** → **L1 流式行规划边生成边 `_plan`/`assess` 边串行 `_dispatch` + 零网络 `LocalDecider` + 事件驱动短 settle + 元素 `#N` 优先** → **L2 双模型极速竞速（`kimi-k3.2-flash` low vs `deepseek-v4.1-flash` none 默认 `race`）+ 稳定前缀缓存 + 说话中途投机预规划（partial 快拍照相）** | 实测 Flash 模型 TTFT 约 1.1–2.9s，若每步都问模型必慢；三层叠加让能本地决定的几十毫秒动手、必须模型的压到最快 |

### 2.3 本地模型与接口真实探针基线（2026-12-27 在本机实测，非估计）

- **进程与端点**：本机已运行 `python -m wb_proxy --host 127.0.0.1 --port 18888 --accounts-dir D:\Tools\workbuddy2api-hub\accounts-readonly`（WorkBuddy 账号池本地转发器）。它提供标准 OpenAI 兼容接口 `http://127.0.0.1:18888/v1`（`GET /models`、`POST /chat/completions` 均可用），绑定在 `127.0.0.1` 回环地址。
- **密钥事实**：OpenCode `opencode.jsonc` 中 `providers.local-relay.settings.apiKey` 里的值在该代理上返回 401（报错提示从面板设置页复制）；代理真实生效的本地 key 存于 `accounts-readonly/settings.json` 的 `api_keys`（元素为含 `id` 与 `key` 字段的对象，取 `"key"` 键值，实测 200）。**两者都只读用于本机配置，绝不写入源码或提交。**
- **`/v1/models` 实测返回 30 个模型**，其中 Flash 相关含：`deepseek-v4.1-flash`、`kimi-k3.2-flash`、`glm-5.3-flash`、`hy4.1-flash`、`minimax-m3.1-flash` 等（**实时列表中没有名为 `kimi-k3.3-flash` 的模型 ID**，用户口述的 Kim Flash 对应可用 ID `kimi-k3.2-flash`，模型 ID 做成纯配置项可随时改）。
- **视觉能力实测**（发送 64×64 纯红 PNG data URL）：`kimi-k3.2-flash` 与 `deepseek-v4.1-flash` 均正确回答 `'Red'`——**两者在该端点都支持图片输入**！
- **思考开关与格式实测**：
  - `deepseek-v4.1-flash` 传 `reasoning_effort="none"`（或 `thinking:{"type":"disabled"}`）时返回 `reasoning_tokens=0`、`reasoning_chars=0`，**完全无思考**。
  - `kimi-k3.2-flash` 传 `reasoning_effort="none"` 不支持全关（被代理映射成默认档位，仍吐 12 个思考 token）；传 `reasoning_effort="low"` 时仅吐 **2–15 个**思考 token。SSE 读取层统一丢弃 `delta.reasoning_content` 字段只消费 `delta.content`。
  - 未给严格格式提示时 `deepseek-v4.1-flash` 会输出英文散文和 `<click>{...}</click>` 自定义标签；给精简行格式 system 提示后，直接输出纯文本行 `type #3 "Beijing weather"\npress #7`（**11 个 completion token 完成 2 步，零废话**）。这证明**行格式提示纪律 + 白名单过滤是低延迟的硬前提**。
- **接近真实负载延迟实测**（合成 1280×720 色块 PNG 17KB + 80 行元素表，约 1812–1884 prompt tokens；`temperature=0`，单样本参考）：

  | 模型与参数 | 思考 token | 首个完整换行动作行（TTFCL） | 整批 2–3 行完成 | 第二次相同前缀缓存命中 | 缓存命中后首完整行 |
  |---|---|---|---|---|---|
  | `kimi-k3.2-flash`（`reasoning_effort="low"`） | 14–15 | **1273ms / 1444ms** | 1363ms / 1551ms | 1792/1884（95%） | 1444ms |
  | `deepseek-v4.1-flash`（`reasoning_effort="none"`） | 0 | **2881ms（冷）/ 1889ms（热）** | 3174ms / 2326ms | 1536/1812（85%） | 1889ms |

- **池 credit 与物理含义**：返回 `usage` 中带 `credit` 字段（上述小请求每次约 `0.01` 池内额度，`wb_proxy` 后台负责账号池调度）——对使用者而言不收 OpenAI 账单，但双模型 `race` 每次规划会同时占用两个请求/池额度，因此 `planner_strategy` 提供 `race`（速度最快，默认）与 `single`（省额度）及 `hedge` 三档自由切换。由于 `wb_proxy` 背后连接远端账号池推理（非本机 CPU 跑大模型权重），**单次模型 TTFT 物理基线约 0.8–2.0s**，因此“超级快”绝不能建立在“每步问一次模型”上，必须靠 L0 本地反射零模型直达 + L1 一次规划多步紧凑行连续执行 + 说话中投机预规划。
- **语音本地资产实测**：本机已安装 SAPI 中文语音 `Microsoft Huihui Desktop`（实测合成 16kHz 单声道中文声波成功，可用于真实语音回放测试与可选本地 TTS）；`sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20` 模型已从官方 release 下载并解压（含 INT8 量化编码器 `encoder-epoch-99-avg-1.int8.onnx` 181.9MB、解码器 13.1MB、joiner 3.2MB），SHA256 已落盘清单。默认 ASR 使用 **INT8 模型** 在 CPU `num_threads=2` 运行，争取 RTF 远低于实时 1.0。

---

## 3. 目标、非目标与反目标

### 3.1 目标（Goals）

- **G1 实时语音边说边控与改口**：本地流式 ASR 常开持续出 partial，支持说话中触发本地可逆准备/本地反射与**说话快照投机预规划**、同一 `utterance_id` 持续合并同一句、说错改口毫秒级冻结旧队列并用最新上下文立即重规划；F8 PTT 与文字输入并行可用。
- **G2 极速通用视觉/元素模型闭环**：默认 Kimi Flash / DeepSeek Flash 双模型 `race` 竞速、纯文本紧凑行语法流边生成边执行、`generate:false` 不需要（HTTP 自包含）、`reasoning_effort` 按模型实测固定（Kimi `low` / DeepSeek `none`）、本地零网络 `LocalDecider` 安全预评估与执行重叠、`#N` 元素命令优先、事件驱动锁外短 settle；**严禁为特定测试写死分支**。
- **G3 毫秒级改口与接管**：非自身键鼠（含远控注入）、Esc Esc、本地硬停词毫秒级停止未执行注入并释放按键；本地 `epoch`/`revision`/`plan_round_id` fence 与客户端 `min_valid_*` max 收敛保证不僵死、不复活旧动作。
- **G4 受控多类并发**：模型请求竞速、单机多进程后台 UIA 并行、非前台与用户前台并行、前台 lease 公平轮转、M4 跨多台远程 VM worker 真并行；锁外网络与确认、锁内短提交。
- **G5 硬安全与隐私底线**：完整保留上游 `SafetyGate` 与 `Brain` 安全链路；可信确认卡 + 执行端 400ms 前台 HID 静默票据；密码不代打；`frames_held` 双端熔断；本地 ASR 音频不出本机；发往模型厂商的只有屏幕图像和脱敏任务文本（UI 明示披露）。
- **G6 本机与远控兼容**：在装有 ToDesk / GameViewer 虚拟显示适配器环境稳定抓屏（WGC 主用 + GDI 兜底），HUD 预览不挡点击、尝试防入镜，精确区分自身 `EVENT_TAG` 注入与非自身用户/远控输入。
- **G7 真机可证与通用性**：所有验收由 AI 本人运行命令并留存原始输出；包含动态随机数值任务、多种应用与布局、改写措辞测试以及真实 SAPI 中文声波实时流式回放测试，区分模拟桩与真实结果。

### 3.2 非目标（V1 不做）

- 游戏反作弊绕过、内核 HID 驱动；不操作 UAC 安全桌面、锁屏界面；高于自身完整性级别（IL）的管理员窗口不做输入注入。
- 不做自动绕过验证码、无人值守支付/金融交易、自动读取或代打密码字段内容（密码由用户手输）。
- 不重写 macOS 客户端，不给旧 `freefall-windows` 增加 FastLane 并发能力。
- 不开放模型任意 JS（CDP `eval`）或任意 Shell/PowerShell 脚本自动执行（V1 协议不包含这两个通道的实现，客户端遇到未知 `channel` 直接拒收）。
- 不做代码签名证书采购与在线自动更新（构建产物未签名状态如实说明）。
- 不在本机 Iris Xe 核显上运行 7B+ 本地视觉大模型或 CUDA-only 决策模型作为主链路。

### 3.3 反目标（做了就算失败）

- 为了快关闭或绕过 `SafetyGate` 硬规则 / floor / `always_ask`，让普通 `allow` 带上 `confirmed=true`，或让确认卡可被模型/agent 注入点击。
- 用户发出接管（碰鼠标键盘/Esc）后，AI 仍在继续向系统注入输入；或把非自身的远控/用户输入误判成 AI 自己发的。
- 因代次计数在多端各自加一导致改口/接管后新命令被永久拒绝（僵死），或因取消竞态导致旧 `epoch`/`revision` 的动作继续执行。
- 两个并发任务在同一前台桌面或同一目标进程的 UI 状态上交错写入，或把 A 任务的字符打进用户的窗口。
- 把“多个模型请求在飞”当成“多任务同时控制桌面”宣传；把模拟桩模型延迟当成真实模型延迟。
- 记录明文密码或 `type` 全文到日志；未经同意把屏幕/音频发给未披露服务；投机分支失控导致费用暴增。

---

## 4. 方案对比（Approaches）

| 方案 | 内容 | 优势 | 代价 / 未选原因 |
|---|---|---|---|
| **A（已选）Freefall 大脑 + 新 Rust `winlive` 客户端 + FastLane** | 复用 Freefall Python 安全门与 Windows Rust 底座；新增 `/fastlane/v1/session`、`FastSession`、FastCoordinator；本地 ASR + 本地免费 Flash 行流规划 | freefall 安全资产直接复用；回环 IPC 毫秒级；不破坏旧协议；三层极速执行与多通道并发干净 | 有 Python 常驻；需严密状态机测试 |
| B sayhand 单 Rust 内核移植安全门 | sayhand 单体内重构多任务 | 单 Rust exe | Rust 门只有规则子集；完整 Python gate 语义移植极易漏 floor |
| C 最小改 sayhand 拼装 | 只修 sayhand 采集/标签/最小门控 | 几天出演示 | 安全与多任务并发硬伤，人类未选 |
| D GPT-Live / OpenAI WSS 原生委派 | OpenAI Live + Responses WSS steer | 服务端托管编排 | **锁定 OpenAI（用户明确禁用）**；`wb_proxy` 不支持 OpenAI Responses WSS；服务端上下文不可变图复杂 |

## 5. 运行环境与硬约束

1. **本机硬件与远控环境**（实测）：
   - i7-1260P（12 核 16 线程）、16GB 内存、Intel Iris Xe 核显，无 NVIDIA CUDA GPU。
   - 存在 ToDesk Virtual Display Adapter 与 GameViewer Virtual Display Adapter（模型视觉规划只依赖清晰截图，抓屏优先用上游 `freefall_windows` 的 Windows Graphics Capture，失败回退 GDI 全屏 BitBlt 兜底）。
   - 当前桌面会话处于可交互未锁屏状态（已用 `OpenInputDesktop` 实测），真实 GUI 测试只操作测试专用程序（自带 Fixture / `winlive-fixture` / 测试拉起的记事本或计算器实例），绝不向用户私人窗口输入。
2. **工具链现状**（2026-12-27 实测与配置）：
   - Python **3.13.10**（`D:\Tools\Python\SDK\python3.13\python.exe`），禁止 `import audioop`（音频重采样用纯 Python/线性插值或 numpy 自带数组运算）。项目 venv 位于 `D:\Users\liufu\Desktop\xm\skydive-fusion\.venv`，官方 PyPI（`https://pypi.org/simple`）直连可用（清华源在本办公网返回 403）。
   - `sherpa-onnx==2.0.4` 已安装（`cp313` 预编译 wheel），INT8 中英双语流式模型已解压并计算 SHA256 清单。
   - VS BuildTools 在 `D:\Tools\Microsoft Visual Studio\18\BuildTools`（MSVC 14.50），自带 CMake 在 `Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin`。**注意**：本机 Windows Kits 目录缺 `Include`/`Lib`（MSVC 链接 `kernel32.lib` 报 LNK1181），已用免管理员的微软官方 NuGet `Microsoft.Windows.SDK.CPP.x64`（提供 `um/x64`、`ucrt/x64` 库）与 `Microsoft.Windows.SDK.CPP`（提供 `shared`/`ucrt`/`um` 头文件，版本 `10.0.22621.3233`）解压到 `D:\win-sdk`，由 `scripts/fastlane-cargo.cmd` 调 `vcvars64.bat` 后调用 `scripts/fastlane-sdk-env.cmd` 注入 `LIB` 和 `INCLUDE`。
   - Rust 已通过官方 rustup 安装用户级 stable MSVC（**rustc 1.101.0 / cargo 1.101.0**，≥1.88 满足 edition 2024），`CARGO_TARGET_DIR=D:\ft-target`（短路径防 LNK1104）；FastLane 构建统一走 `scripts/fastlane-cargo.cmd`。
   - **不使用 WebRTC Live 视频编码，因此不需要 OpenH264 / NASM**，Rust 编译链更轻更稳。
3. **模型端点、密钥与依赖纪律**：
   - 默认模型端点 `planner_base_url = "http://127.0.0.1:18888/v1"`（本机 `local-relay`/`wb_proxy`），Key 从 `FASTLANE_MODEL_API_KEY` 或本机 `wb_proxy` `accounts-readonly/settings.json` 自动读取；**任何源码、测试、文档、提交、日志与遥测中不得写入真实 key 字符串**。测试若需断言鉴权头，只断言“非空且与运行时解析值一致”，不打印值。
   - 新增 Python 运行时依赖仅 `sherpa-onnx==2.0.4`（HTTP SSE 复用上游已 pin 的 `httpx==0.29.0`，图像复用上游已 pin 的 `pillow==13.0.0` 与 `mss==10.2.0`，测试复用 `pytest==9.2.0`）。新增依赖时同步维护 Windows lock 哈希清单。
   - FastLane Rust crate 只复用 workspace 已有 pin 依赖（`freefall-client-core`、`freefall-windows`、`freefall-protocol`、`serde`、`serde_json`、`tungstenite`、`windows`）与纯标准库（SHA256/HMAC-SHA256 用约 90 行纯 Rust 自实现并用 RFC 向量测试），尽量不增加新外部 crate。
   - 发往模型的图片仅 JPEG（长边 ≤1024，质量 70 左右），密码管理器窗口区域由上游 `WinCapture` 涂黑。

## 6. 总体架构与仓库结构

### 6.1 进程与职责拓扑（本机）

- **进程 1：Python Brain（fork 自 Freefall）**
  - 支持两种启动方式，共用同一 `FastLaneHub` 与 `FastCoordinator`：
    - 独立 FastLane 服务入口 `python -m freefall.fastlane.server --port <port>`：用 `websockets.serve` 在 `127.0.0.1` 直接监听 `/fastlane/v1/session`（启动快、零旧会话状态，测试与日常使用主力）；
    - 集成进上游 `Hub`：`Hub.websocket` 顶部按 `ws.request.path == "/fastlane/v1/session"` 分流给 `FastLaneHub`（其余 `/v1/session` 原逻辑零改动）。
  - 默认不开放任何非回环监听；仅当 M4 显式配置 TLS `worker_listen`/`worker_port`/证书与 worker token 时才启动独立 `wss://` worker 监听器。
  - 职责：任务协调器 `FastCoordinator`（`TaskContext` 状态机、`ResourceLocks` 资源锁、前台 lease 代理）、`ConfirmBroker`、ActuationBroker、每任务持久 `FastGate`、每微批轻量 `FastTaskBrain`、HTTP SSE 行流规划器 `LinePlanner`（race/hedge/single）、本地流式 ASR 工作线程 `LocalASR`（`sherpa-onnx` INT8）与统一中文 `EarGate`、L0 本地反射器 `reflex.py`。
- **进程 2：Rust `freefall-winlive.exe`（新 crate `clients/winlive`）**
  - 复用上游 `freefall-windows` 的真实 Windows 后端（WGC 抓屏与 JPEG 编码、UIA 树读取 `WinAx` 与 `AxAction` pattern 执行、密码管理器涂黑）与 `freefall-client-core`（行解析 `lines`、坐标映射与事件规划 `plan`、隐私元素表 `privacy::element_table`/`gate_table`、`EVENT_TAG`）。
  - 自建核心实时能力：自有 **2ms 间隔极速 `SendInput` 注入器（`dwExtraInfo = EVENT_TAG`）**（替代上游 15ms/字的 `TYPE_GAP_MS`，每个字符切片间检查本地取消/代次与 `monitor::user_input_count()`，用户一碰键鼠几毫秒内停手）；输入钩子（`Monitor` 识别非 `EVENT_TAG` 输入、Esc Esc）；前台可中断 lease 单一执行线程；多线程后台 UIA 执行器（按 PID 互斥、跨 PID 真并发）；受限 `window_msg` `PostMessageW`；原生可信确认对话框（默认焦点在“取消”，确认窗口加入 `protected_uia_windows` 禁止模型 UIA 触碰）；预览覆盖（不激活 `WS_EX_NOACTIVATE` 置顶透明窗口）；原生独立看门狗线程（监控脑心跳 `AtomicU64` 超时直接释放按键并停止派发）。
- **UIA 调用模型**：
  - 复用 `WinAx`（COM MTA，上游 `win::init()` 已做 `CoInitializeEx(MULTITHREADED)` + `CoIncrementMTAUsage` 防公寓提前卸载）在多 worker 线程中各持独立 `WinAx` 实例执行；每个元素命令先在**同一个 `WinAx` 实例**上重新 `tree(target, region, frame)` 刷新其内部元素句柄缓存，再在新鲜 `element_table` 中找到对应元素调用 `act`（上游 `ax.act` 内部按 `plan_act` 执行 Invoke/Toggle/Select/Expand/Focus/`SetValue(current+text)`，并拒绝后台抢焦点与密码读取——我们在此基础上把密码类拒绝映射为 `password_manual_only`）。

### 6.2 为什么新路由 + `SessionView` + 每微批轻量 `Brain` 壳能复用上游安全代码且安全并发

1. 上游 `Brain._plan(cmd)`（`loop.py:1619-1768`）已经完整维护并返回 `targets`（像素点击命中的最小元素 + `offscreen` 对照命中、焦点目标、敏感字段目标）、`held`（计划 held 集合）、`app`、`screen`（含 `offscreen` 名字，供弱字段名 floor）、`blind`（表缺失或旧于本帧时的说明，触发 `unread` 强制确认）、`focus`（Delete floor 焦点）与 `request`（只放用户原始任务文本）。同时它同步推进 `_focus`、`_pointer_at`、`_planned_held` 供后续流式步骤按“前面步骤会成功”的假设预评估——这正是上游 `loop.py:3074-3124` 边流式生成边 `assess` 的机制。
2. 上游 `Brain._dispatch(cmd, timing, frame, assessment, plan)`（`loop.py:2253-2669`）已经包含：`refuses`（Guide/背景全局快捷键/超长 type）、重复守卫（`_repeats`/`_opened_again`/`_same_line_stuck`）、`assess` 并发结果收集、`_secure_focus_asks`、`_resend_verdict`（防二次发送）、`_blind_commit_verdict`（无表盲点 Send/Submit/Pay 保护）、`_finalize`（`in_order_verdict` + 用户确认回调一次）、`remember_typed` 隐私分类、`_flagged`（仅在 `verdict.confirmed=True` 时打 `confirmed`、fast path 打 `ax_only`）、focus/前置焦点检查（`_refocus`/`_still_in_front`）、`_restore_gate`（pre-send 失败回滚 `held`/`typed_line`）、`_sent` 发送账本与 `_note_typed`。
3. 文件锁 `acting()` 只在 `Brain.run()`（`loop.py:4457`）与 `SessionBrain.raw()`（`server/dispatch.py:1288`）外层被 `with self.acting()` 进入；**基类 `Brain._dispatch` 本身完全不碰 `acting()`**，也不走 `SessionBrain._dispatch`（`server/dispatch.py:889-953`）里的 `_start_cmd`/`keys_elsewhere`/`refuses_link_after_not_found` 和末尾的 `killswitch.trigger("command failed or denied")` 等回合耦合逻辑（`SessionBrain` 虽在类上设了 `stops_on_refused_line = False`，但它的 `_dispatch` 末尾在 `error` 或 `verdict=="deny"` 分支仍会 `self.killswitch.trigger(...)`，见 `dispatch.py:943` 起——这正是我们不能继承 `SessionBrain` 的直接源码原因）。基类 `Brain._dispatch` 的 `_stop_on_refused` 仅受类属性 `stops_on_refused_line` 控制。我们令 `FastTaskBrain.stops_on_refused_line = False`，由外层 `step_loop` 根据 `FastWireSink` 记录的精确 `outcome` 做确定性的“瞬时忙重试 / 结束本微批 / 释放按键”，文件锁统一由外层 `ActuationBroker` 管理。
4. 上游 `WireGate` / `WireSink` 会读写 `s.cmd_id`、`s.held`、`s.state`、`s.mode` 等属性。我们**不**让多个任务共享同一个 `Session` 对象，而是给每个 `TaskContext` 一个专属的 **`SessionView`** 对象（实现上游代码需要的全部 `s.*` 接口，内部对共享 socket 收发统一委托给所属 `FastSession`，但 `cmd_id`、焦点时间戳、`held` 引用、路由上下文等可变字段都属该任务独有）。因为**同一任务内 `_dispatch` 严格串行一次只跑一条命令**，`view_session.cmd_id` 在其 `_dispatch` 执行期间绝不会被同任务下一条命令改掉；不同任务有不同 `SessionView`，`cmd_id` 由 `FastSession` 全局单调分配器发号保证在整条 socket 上唯一，`FastSession` 的 `pending` 字典按显式 key 存取，接收 `computer.command.results` 时对每个结果检查 `r["cmd_id"] in pending` 即 `resolve(r["cmd_id"], r)`——跨任务 ack 永不串包。

### 6.3 外层仓库与目录结构

工程位置：`D:\Users\liufu\Desktop\xm\skydive-fusion`（已从本地克隆初始化并 checkout 分支 `fastlane` 于基线 `855d3ee`，`upstream` 指向官方 Freefall URL）。布局：

```text
src/freefall/fastlane/
  __init__.py
  config.py            # FastLaneConfig、范围校验、本地 key 解析（env/.env/wb_proxy settings，绝不打印）
  protocol.py          # 21 字节头 ">BdIQ"、canonical hash（8 键 cmd_sha256）、信封工具、常量
  session.py           # FastLaneHub、FastSession（单写者锁、pending 关联表、视图缓存、帧配对、输入回执路由）
  session_view.py      # SessionView（每任务独立 s.* 门面，state/state_t 动态引用 FastSession）
  task_brain.py        # FastTaskBrain(Brain)、FastWireSink(Executor)、run_step_batch 与统一 Intake
  safety.py            # FastGate(WireGate)：仅覆写 async ask() 走 ConfirmBroker
  confirm_broker.py    # ConfirmBroker（user_pending / approved_tokens、哈希与票据单次消费、撤回）
  locks.py             # ResourceLocks（ResourceKey 字典序加锁、FIFO 公平与超时）
  coordinator.py       # FastCoordinator（任务状态机、L0/L1 调度、revise_task 本地改口、nack/接管分级）与 ActuationBroker
  line_rules.py        # 短别名规范化、行白名单与类型长度硬校验、LineStream（包装上游 LineParser）
  planner_http.py      # OpenAI 兼容 HTTP SSE 行流规划器（race/hedge/single、流取消、连接池保活、退避）
  prompts.py           # 字节恒定的 SYSTEM_PROMPT_LINE 中文行格式与安全提示
  state.py             # commit_log（append-only receipt_seq）、ReceiptEntry、TaskContext 数据结构
  route.py             # route.py 路由矩阵与客户端准入对齐（channel、mode、pid、pid_start、锁键）
  budget.py            # BudgetLedger（池 credit / 请求数预算、全局 Semaphore(6)、退避参数）
  ear.py               # EarEvent、中文 EarGate（无空格中文、同句合并、改口/暂停/取消/恢复严格词表）
  asr_local.py         # sherpa-onnx INT8 流式识别线程、端点/静音分段、PTT flush、SHA256 模型校验
  instant_zh.py        # 通用中文正则模板（打开/滚动/直点/输入回车等参数化模板，非硬编码场景）
  resolver.py          # 本地 ElementTable 名字规范化与唯一匹配（Resolver）
  reflex.py            # L0 本地反射（把本地模板结果转成普通 Command 走 run_step_batch，绝不绕过安全门）
  server.py            # 独立 FastLane 服务启动器（python -m freefall.fastlane.server）

clients/winlive/
  Cargo.toml           # 加入 clients workspace members（依赖仅复用 workspace 已有 pin）
  src/
    main.rs  proto.rs  sha.rs  safety_local.rs  fast_input.rs
    uia_exec.rs  background_msg.rs  confirm_ui.rs  lease.rs  watchdog.rs  client.rs  overlay.rs
  tests/               # Rust 单测与 schema examples 对齐测试（集成测试按需特性开关保护）
  src/bin/winlive_fixture.rs  # 带中文/英文多按钮、多文本框、密码框的可参数化位置测试窗口

protocol/
  fastlane-protocol.v1.json    # 完整 JSON Schema（draft 2020-12，additionalProperties:false）+ examples
  fastlane-hash-vectors.json   # Python 生成的 canonical hash 黄金向量（Rust 测试共享比对）

scripts/
  fastlane-cargo.cmd   # vcvars64 + Windows SDK NuGet 路径 + 短 CARGO_TARGET_DIR 包装
  fastlane-sdk-env.cmd # 免管理员 SDK LIB/INCLUDE 路径注入（本机生成）

tests/fastlane/        # Python pytest 测试（单元/契约/fuzz/parity/真实模型与真机语音 e2e）
```

## 7. FastLane 协议完整规格（定稿字段表）

> **协议变更纪律（回应评审第 12 条）**：本节与 `protocol/fastlane-protocol.v1.json` 给出的消息类型、字段名与类型是**完整定稿契约**。Schema 一律 `additionalProperties:false`。**Builder 不得自行改名、删除或新增公开字段。** 若实施中确实发现未列出的通用错误信息需求，只能使用已定义的 `error` / `reason` 字段表达；如确需结构性新字段，必须先修改 schema、补充 example、更新 Python 与 Rust 两侧模型及双向序列化测试（§12.1）并在提交说明中记录，严禁绕过测试私加字段。本节未提及的旧 `freefall-protocol.v1.json` 消息字段不属于 FastLane 通道契约。

### 7.1 连接、监听器与认证

- **本地明文回环监听**：复用 Freefall 的 `ws://127.0.0.1:<loopback_port>`。`Hub.websocket` 顶部加 path 判断：`path == "/fastlane/v1/session"` 交给 `FastLaneHub.handle_ws(ws, tls=False)`，其余完全走原代码。该路由只接受 `role in ("app", "local-client")`。
- **远程 TLS worker 监听**：仅在配置显式提供 `fastlane.worker_listen`（非空 IP/主机）、`fastlane.worker_port`、`fastlane.worker_tls_cert`、`fastlane.worker_tls_key`（文件必须存在）和至少 1 个 worker 令牌配置时启动第二个 `websockets.serve(..., ssl=tls_ctx)`。它只接受 `path == "/fastlane/v1/session"` 且 `role == "worker"`；Worker 鉴权使用 WebSocket HTTP Upgrade 请求头 **`Authorization: Bearer <worker_token>`**（从 `ws.request.headers.get("Authorization")` 读取，校验 SHA256 常量时间比较；token 不进 URL query、不进 JSON、不打日志）。TLS 证书为配对时生成的自签证书；worker 端配置保存**服务器证书 SHA256 指纹**（`tls_cert_sha256`），Rust 端使用 `rustls` 自定义证书验证器核对叶子证书 SHA256 精确相等 + 证书有效期未过期（首次配对通过带外/本地手工抄录指纹完成，杜绝自签 TOFU 中间人）。
- **`owner_only` 与角色规则**：
  - `FastLaneHub` 若随带 `FREEFALL_OWNER_TOKEN` 启动的 brain 运行（`owner_only=True`）：只接受带有效 `owner_proof` 的 `role="app"`（同一桌面 `target_id` 同时最多 1 个在线 `app`）以及通过 TLS 监听认证的 `role="worker"`；拒绝 `local-client`。这与上游 `Hub` 的 owner 安全语义一致（上游只限制谁有权，FastLane 允许 1 个 app 加 N 个不同 worker 连接）。
  - 手工启动的无 token brain（`owner_only=False`）：允许 `role="local-client"` 从 loopback 连入；`local-client` 的 `owner=False`，不能绕过客户端本地模式上限，Drive 仍需 brain `drive_allowed=True` 或本地配置允许并经客户端用户确认。
  - **HMAC 域分隔符**：本机 `app` 证明使用 `"fastlane owner app\n" + nonce` 与 `"fastlane owner brain\n" + nonce`（HMAC-SHA256，`owner_token` 32 字节随机 hex，经子进程环境变量 `FREEFALL_OWNER_TOKEN` 传递，与旧协议证明域不通用）。`nonce` 16 字节随机 hex，单次有效（已用 nonce 集合上限 10,000 条，超出拒绝或淘汰最旧并告警；简单采用上限满后拒绝新 nonce 并要求重启会话清理，防无界内存）。
  - **视图与发帧顺序**：未收到 `session.created` 且校验回证 `owner_proof` 匹配前（无 token 的 `local-client`/`worker` 则在 `session.created` 前）客户端**不得发送任何截图帧、音频帧、`ax.elements` 或 `client.state`**；仅可发 `session.create`。

### 7.2 角色、桌面目标与视图命名空间

- **`DesktopTarget` 与 `FastSession` 严格 1:1 绑定**：
  - 一条 `/fastlane/v1/session` WebSocket 连接 = 一个 `FastSession` = 一个独立的物理/虚拟机桌面输入命名空间 `DesktopTarget`。
  - `target_id` 由大脑分配，不由客户端自封：
    - 本机 `app`/`local-client` 主会话：`target_id = "local"`（同一 `FastLaneHub` 同时最多一个 `"local"` 会话在线；模拟测试环境显式 `--sim-target-id` 才允许多个 `"sim:<name>"` target）。
    - `worker` 会话：`target_id = "worker:" + authenticated_worker_name`（名字取自令牌配置表中的登记名，而非客户端任意声称的 `worker_name`；若 `worker_name` 提供则必须与登记名一致）。
  - `FastSession` 持有本连接的 `pending: dict[str, Future]`、视图缓存 `views: dict[int, ViewState]`、心跳与单调时钟映射。发往该 target 的 `computer.commands`、`ax.query`、`fl.lease.*`、`computer.safety.*`、`fl.confirm.begin`、`computer.input.cancel`、`say`、`ink.draw` 全部从该 target 绑定的这个 `FastSession` 发送（只有给操作者看的 `confirm.request` 可以路由到另一个 `app` 会话，由 `ConfirmBroker` 专门管理，不走执行会话的命令 `pending`）。
  - **`FastSession.pending` 关联键空间唯一分配表（所有消息接收处理严格按此表 resolve，前缀互不重叠，数学上零碰撞）**：

    | 请求类型 | 发送时 `pending` 键 `K` | 响应消息 | 收到响应时的 `pending` 查找规则 |
    |---|---|---|---|
    | `computer.commands`（每发 1 条） | `cmd_id`（形如 `c_<12位数字>`，不带任何前缀） | `computer.command.results` | 对每条 `r` 执行 `fut = self.pending.pop(r["cmd_id"], None)`；`fut` 存在且未 done 则 `fut.set_result(r)`（按结果自带 `cmd_id` 精确匹配，绝不比较单一全局 `current cmd_id`） |
    | `ax.query` | `"ax:" + query_id` | `ax.elements`（带 `query_id`） | 若 `data.get("query_id")` 非空：`self.pending.pop("ax:" + data["query_id"], None)` 存在则 `set_result(data)`（无论 `ok` 是 true 还是 false 都 resolve future，由调用方检查 `data.get("ok", True)`）；无 `query_id` 的主动推送只更新 `views[view_key].element_store` 缓存 |
    | `fl.lease.request` | `"lease:" + req_id` | `fl.lease.reply` | `self.pending.pop("lease:" + data["req_id"], None)` 存在则 `set_result(data)`；200ms 超时未回复由超时协程 pop 掉并视为 `granted=false` |
    | `fl.confirm.begin` | `"cready:" + confirm_id` | `fl.confirm.ready` | `self.pending.pop("cready:" + data["confirm_id"], None)` 存在则 `set_result(data)`；1s 超时视为未就绪（`ConfirmBroker` 取消本次确认） |

    说明：`computer.commands` 的 `cmd_id` 恒以 `"c_"` 开头且后跟 12 位数字，其余三类 key 分别带 `"ax:"`/`"lease:"`/`"cready:"` 前缀，四类键集合两两不相交；同一 key 在 `put` 前原子递增对应 ID（`serial` 计数器、`uuid4().hex`），写入 `pending` 与 `send_json` 之间的 await 间隙若发生断连，连接关闭回调统一遍历 `pending` 所有 future 置 `None`/取消并清空字典（防悬挂泄漏）。所有请求统一通过 `FastSession.request_pend(key, kind, timeout_s, **data)` 发送（在第一个 `await` 之前同步完成 `pending[key] = future` 注册，之后加锁写出 envelope，再 `await asyncio.wait_for(asyncio.shield(future), timeout_s)`；超时分支只清理自己那个 `key` 的 `pending`，不碰其他 key）。
- **`view_key` 命名空间**：只在**本条 `FastSession` 连接内唯一**（不同连接可有相同 `view_key`，大脑侧 `ViewState` 全部挂在各自 `FastSession.views[view_key]` 下，从不建全局 `view_key` 字典）。
  - `view_key = 0`：保留表示**本连接的主显示器/主屏幕视图**（在本地 app 连接上是本地主屏；在 worker 连接上就是该 worker VM 的主屏）与麦克风音频流的归属 ID。客户端在 `session.create.views` 中必须声明 `view_key: 0`。
  - 非零 `view_key`（1..2^63-1）：表示特定目标窗口或额外视图，**只能由客户端 C→B 在 `session.create.views` 或后续 `fl.view.define` 中注册**；`session.created` 不含 `views` 声明，而返回 `accepted_views` 与 `rejected_views` 告知客户端哪些注册被大脑接受。

### 7.3 二进制媒体帧格式（21 字节自描述头）

每条二进制 WS 消息 = `struct.pack(">BdIQ", kind, ts, seq, view_key)` + `payload`：

- 头部大端 `>`（无填充）：`B`（kind:uint8，1B）+ `d`（ts:float64 秒，8B）+ `I`（seq:uint32，4B）+ `Q`（view_key:uint64，8B）= **21 字节**。PCM 数据本身为 little-endian 有符号 16 位整数。
- `ts`：**客户端会话单调时钟秒数**（客户端进程用 `Instant`/QPC 计算距会话开始的秒数；所有客户端发出的时间戳——媒体头 `ts`、`client.state.ts`（信封 `ts` 也统一用该时钟）、命令回执 `at`、lease `hard_deadline_t`、`confirm` 本地时刻——都使用这一个客户端时钟基准；信封顶层 `ts` 亦同）。大脑本地维护 `clock_offset_s ≈ brain_mono_now - client_ts` 平滑偏移用于跨端时间比较，并在计算跨端阈值时加保守余量。`hold_generation`（整数）通过 `media.frame.meta` 传递（见下）。
- `seq`：在 `(连接, kind, view_key)` 内从 1 严格递增（新连接/新 view 重置 1）。非递增或 `ts` 非有限数/负数 → 丢弃该帧并累计告警计数，不崩溃。
- `kind` 与负载：
  - `1`：`screen_frame`，JPEG bytes（≤8 MiB）。`ts` = 像素从屏幕/窗口**被采集的时刻**（客户端单调时钟，不是 JPEG 编码完成时刻，保证大脑能判断“像素是否在命令注入之后被拍到”）。
  - `2`：`audio_in`，**PCM16LE 单声道 16000 Hz**，每块建议 40ms（1280 字节），单块上限 200ms（6400 字节）。`view_key` 必须为 0。**本地流式 ASR（默认语音路径）在开启语音监听时持续发送**（常开监听或 PTT 按住期间同一通道连续发送；语音只到本机回环 Python 进程本地识别，绝不发往任何外部服务器）。
  - `3`：`voice_out`，**PCM16LE 单声道 24000 Hz**，B→C，仅当用户开启语音回复且使用支持 TTS 的链路时发送（默认关闭）。

### 7.4 文本消息完整清单

统一文本信封（JSON，UTF-8，单条文本消息 ≤ 4 MiB）：
`{"v":1, "type": string, "id": string(1..64), "session": string|null, "ts": number, "data": object}`。
`id` 发送方生成 `"e_"+32 hex`；`v=1` 必填整数；`ts` 发送方时钟秒；除 `session.create` 外 B→C 消息 `session` 必填本会话 ID。所有对象 `additionalProperties:false`，所有字符串设 `maxLength`（标识符 ≤64，路径/标签 ≤256，错误说明 ≤512，用户/模型长文本 ≤20,000 等，schema 中逐项写明）。未知 `type` 收到后回 `fl.error` 并关闭协议违规连接（连续 5 次 bad_message 或首次结构违规直接关闭 WS 1008，保护解析器）。

#### A. 握手、心跳、错误

| `type` | 方向 | `data` 字段（* 为必填，其余可选或有默认） | 语义 |
|---|---|---|---|
| `session.create` | C→B | `v_proto*:1`, `client_kind*:"winlive"`, `role*: "app"|"local-client"|"worker"`, `modes*:["dry-run",...]`（客户端本地允许的权限上限子集）, `mode*: 当前初始模式`, `drive_consent*: bool`（客户端本地用户已显式开启 Drive 才为 true）, `capabilities*: [string]`（建议含 `"fastlane.v1"`, `"ax.query"`, `"multi.view"`, `"trusted_confirm"`（有原生可信确认 UI 时））, `views*: [ViewDecl]`（必须含 `view_key:0`）, `worker_name?: string`（必须与 token 登记名一致）, `sim_target_id?: string`（仅测试配置允许时生效）, `owner_nonce?: string`, `owner_proof?: string`, `consent*: {accepted: bool, screen_to: [string], audio_to: [string], text_to: [string]}` | 首条消息；`ViewDecl` = `{view_key*:uint, kind*:"screen"|"window", pid?:uint, pid_start?:uint, hwnd?:uint, display_id?:uint, label?:string(≤120)}`（`kind="window"` 时 `pid`、`pid_start`、`hwnd` 必填，`pid_start` 为进程创建 FILETIME uint64 整数） |
| `session.created` | B→C | `session_id*: string`, `target_id*: string`, `role*: string`, `owner*: bool`, `accepted_views*: [uint]`, `rejected_views*: [{view_key:uint, error:string}]`, `features*: {local_asr*:bool, trusted_confirm:bool, concurrent_tasks:bool, ptt:bool, race:bool}`（删除 OpenAI 专用 `steer`/`wss` 特性字段，本协议走纯文本行流规划与本地 ASR；Python 与 Rust 同步更新该结构）, `limits*: {max_concurrent_vlm:int, max_batch_steps:int(=8), max_type_chunk:int(=100), max_active_tasks:int}`, `owner_proof?: string|null` | 握手完成；客户端在收到合法 `session.created` 前不发送任何屏幕/音频数据；若 `consent.accepted` 为 false，`features` 中真实执行与云端模型外发保持禁用（只开放本地 dry-run/guide/模拟） |
| `fl.ping` | 双向 | `nonce*: string`, `sent_t*: number` | 每 10s 发送；对端必须尽快回 `fl.pong`；45s 无任何入站帧判连接死亡 |
| `fl.pong` | 双向 | `nonce*: string`, `sent_t*: number` | 回显 |
| `fl.error` | 双向 | `code*: string`, `message*: string(≤512)` | 可恢复协议/请求错误的通知（不含异常堆栈与敏感明文） |

`capabilities` 新增字符串 `"fastlane.v1"`, `"multi.view"`, `"trusted_confirm"`, `"uia.actions"`（在 `ax.elements.fl_meta` 提供动作/pid 元数据）。客户端只有声明了对应 capability 大脑才启用对应字段；`winlive` 默认全部声明它实际实现的能力。

#### B. 视图、帧元数据、元素表与状态

| `type` | 方向 | `data` 字段 | 语义 |
|---|---|---|---|
| `fl.view.define` | C→B | `view*: ViewDecl` | 动态注册非零 `view_key` 视图（字段同 `ViewDecl`，`view_key != 0`）；重复同 `view_key` 且绑定完全相同的定义视为幂等成功，不同的拒绝并回 `fl.error(code="view_conflict")` |
| `fl.view.remove` | C→B | `view_key*: uint`（≠0） | 注销视图；大脑将该视图上未完成规划的任务暂停并标记视图不可用 |
| `fl.view.ack` | B→C | `view_key*: uint`, `accepted*: bool`, `error?: string` | 视图注册确认 |
| `media.frame.meta` | C→B | `view_key*: uint`, `seq*: uint`（与同批 JPEG 二进制帧 `seq` 相同，每个 `view_key` 内 uint32 单调递增不复用）, `ts*: num`（**客户端单调时钟秒，该帧屏幕采集完成时刻**，与 `FastCommandResult.at`、`FastCommandResult` 注入时间戳严格同一时钟域）, `frame:[int,int]*`（JPEG 像素宽、高）, `origin:[num,num]*`（该 JPEG 左上角在虚拟桌面物理像素中的坐标）, `scale:[num,num]*`（物理像素 / 每 JPEG 像素，即 `phys_w/jpeg_w`, `phys_h/jpeg_h`）, `display_id*: uint`, `topology_rev*: uint`, `hold_generation*: uint`（客户端每次进入/清除 `frames_held` 周期递增；正常无 hold 时也带当前代次）, `masked_rects?: [[int,int,int,int]]`（涂黑区域在 JPEG 像素坐标中的矩形，不含内容） | **客户端严格按发送顺序先发二进制 JPEG（`seq`）紧接一条对应 `media.frame.meta`（同 `view_key, seq`）**，两条消息都在同一个 `send_lock` 内连续写出；大脑按 `(view_key, seq)` 暂存最近 64 帧二进制或 meta 配对，收到配对后构造上游 `types.Frame(jpeg=payload, width=w, height=h, t=session_clock.now(), changed=(prev is None or prev.jpeg != payload), meta={"client_ts": meta.ts, "meta_received": True, "display": display_obj, "origin": origin, "scale": scale, "topology_rev": topology_rev, "hold_generation": hold_generation})`，调 **`view_state.ring.push(frame, seq=meta.seq)`**（与上游 `session.py:824-838` 一致：**显式传 `seq=meta.seq`，使 Python `frame.seq` == 客户端 `seq` == `media.frame.meta.seq` == `WireFastCommand.frame_seq` == `ElementTable.frame_seq` 全链路同一编号空间**）；残缺超过 500ms 未配对的项丢弃。因 WebSocket 消息在同一连接有序，且二进制帧头自带 `(view_key, seq)`，不会跨视图错配 |
| `ax.elements` | C→B | `view_key*: uint`, `query_id?: string`（响应查询时回显，主动推送省略）, `table*: string`（`1..64` 字符）, `frame_seq*: uint`, `frame*: [int,int]`（= 对应 JPEG 宽、高）, `elements*: [AxElement]`（**≤150 条**：上游客户端 `privacy::MAX_ELEMENTS = 150`，超出时截断前 150 个并置 `truncated:true`；Python `parse_table` 的硬拒绝线是 `MAX_WIRE_ELEMENTS = 300`，控制在 ≤150 省带宽且绝不触发拒绝）, `offscreen?: [AxElement]`（≤300 条，供 gate 读取名字的无编号元素，`n` 省略）, `truncated?: bool`, `unchanged?: bool`, `fl_meta?: {topology_rev:uint, procs:{"<pid_str>":uint(pid_start)}, el_proc:{"<n_str>":uint(pid)}, el_act:{"<n_str>":[string]}}` | **`elements` / `offscreen` 中每个 `AxElement` 严格为上游 Rust `AxElement` 字段**：`n`(offscreen 省略), `role`, `title?`, `label?`, `placeholder?`, `id?`, `value?`（密码元素永不带）, `enabled?`（仅 false 时给 false）, `dialog?`, `x`, `y`, `w`, `h`（**坐标已经换算到 `frame` JPEG 像素空间**，且中心在 frame 内）。`role` 为归一化角色：`button/field/link/tab/menuitem/cell/row/checkbox/radio/combobox/slider/document/terminal/text/image/group/password`；**密码字段固定 `role="password"` 且不带任何 title/label/value/dialog**（与 `privacy.rs:463,842` 的 `SECURE_ROLE="password"` 一致，Python `_element` 对 `SECURE_ROLES` 也会剥离所有文本键只留 `role/x/y/w/h`）。`fl_meta.el_act` 值为元素支持的动作字符串列表，取值限 `"invoke"`, `"toggle"`, `"select"`, `"expand"`, `"default_action"`, `"set_value"`, `"focus"`（客户端按实际 UIA pattern 填：前四个对应 Invoke/Toggle/SelectionItem/ExpandCollapse；`"default_action"` 对应 LegacyIAccessible DefaultAction，仅在无上述四种现代 pattern 时作最后兜底，与 `uia.rs:480-487` 优先级一致；`"set_value"` 对应 Value pattern；`"focus"` 仅表示可聚焦，后台通道仍拒 focus）。`el_proc` 与 `el_act` 只为 `elements` 中的编号元素提供。大脑侧存储：正文 `data` 交给对应 `ViewState.element_store.receive(data)`（用 `try/except ValueError` 包裹，单张坏表只记遥测并忽略，绝不使连接接收协程崩溃）；上游 `parse_table` 只按名取键忽略额外键，`FastSession` 把 `fl_meta` 与 `query_id` 存入 `ViewState.table_meta[table]` 供路由/锁使用。**`unchanged:true` 增量更新规则**：为保持 schema 简单，`unchanged:true` 消息仍发送 `elements: []`（`offscreen` 可省略或 `[]`），且**必须携带与当前最新表完全相同的 `table` ID 和匹配的 `frame: [w, h]`**——上游 `ElementStore.receive` 只在 `data["table"] == latest.table` 且 `data["frame"] == [t.width, t.height]` 时才推进 `frame_seq`（`elements.py:255-265`），否则静默忽略不推进！同时注意 `parse_table` 会静默丢弃中心点不在 `[w,h]` 内的元素（`_element` 返回 `None`，`elements.py:220-221`），因此 **`route.py` 选元素时必须同时满足 `n in b.table.elements` 且 `fl_meta` 有该 `n` 映射，缺一则拒路由，不能只查 `fl_meta`** |
| `client.state` | C→B | `held*: [string]`（系统当前所有被按住的键名：用户按住 + Agent 按住，规范化名称；无法读取时客户端不发空数组而保留上次并标 `held_unknown`）, `held_unknown?: bool`, `user_held*: [string]`（仅非自身输入按住的键，用于 lease 前判断）, `agent_held*: [string]`（本客户端账本记录的 Agent 按住键）, `cursor*: {x:num, y:num}`, `ax_focus?: {role:string, title:string, context?:string, after_cmd:string}|null`（`ax_focus` 可选，为 JSON `null` 或字段省略时表示当前未知，大脑据此 fail closed；`after_cmd` 为客户端在最近一次影响焦点或完成前台命令时记录的 `cmd_id`（形如 `c_<12位数字>`）；密码焦点固定 `role="password"`、`title=""`）, `user_input_seq*: uint`（每次非自身物理/远控键鼠活动单调递增）, `last_user_input_t*: num`（客户端时钟秒）, `foreground?: {hwnd:uint, pid:uint, pid_start:uint, exe:string}|null`（`exe` 仅可执行文件名，不含路径；窗口标题只在非隐私模式提供在 `window_title?` ≤200 字符）, `frames_held?: string|null`（非 null 表示隐私遮罩熔断中，附原因 ≤200 字符）, `hold_generation*: uint`, `il_blocked?: bool`（当前前台是高 IL 管理员窗口，已本地停手） | 状态变化即发，正常节流 ≤10Hz（紧急 `frames_held`、`user_input_seq` 变化、Esc 立即发）。**`client.state` 是该 `FastSession`（物理桌面 target）级别的全局状态，不带 `view_key`**（系统按键、鼠标位置、当前前台窗口与键盘焦点本来就是该桌面全局唯一的）。大脑把它存为 `FastSession.state: dict`（本消息 `data` 的原样字典副本）与 `FastSession.state_t: float`（收到时的会话单调时钟秒）；各任务 `SessionView.state` 与 `SessionView.state_t` 用 `@property` 直接返回这两个字段（与上游 `s.state` 单一 session 字典的语义一致，所有任务看到同一份权威实时桌面状态）。`held` 字段兼容上游 `sync_held` 与 `WireGate.reported_held` 语义 |

**UIA 查询统一为一套 RPC（消除三套并存与回执错配）：**

| `type` | 方向 | `data` 字段 | 语义 |
|---|---|---|---|
| `ax.query` | B→C | `query_id*: string`（唯一 UUID hex）, `view_key*: uint`, `budget_ms*: uint`（100..1500，默认 600）, `purpose*: "table"|"element_lookup"`, `n?: uint`（`element_lookup` 时指定要重读的元素编号，用于执行前客户端自检或定位器刷新）, `windows_only?: bool` | 请求客户端在 `budget_ms` 内做一次受监督的 UIA helper 查询；客户端用 `query_id` 关联。每视图同时最多一个在飞查询（客户端串行化），结果按 `query_id` 回 `ax.elements`（带 `query_id`），失败或超时也必回一条 `ax.elements` 失败回执（带 `query_id`, `ok:false` 见下） |
| `ax.elements`（错误回执形态） | C→B | 同上，但在失败/超时且没有有效表时发送 `ok:false` + `error:string` + `query_id`（此时 `elements` 给 `[]`、`table` 给 `"none"`、`frame_seq` 给当前最新帧 seq 或 0、`frame` 给当前尺寸或 `[1,1]`） | 正常形态默认 `ok` 省略或 `ok:true`（`ok` 为可选布尔加入 FastLane schema）。大脑收到带 `query_id` 的 `ax.elements` 时**只凭 `query_id` resolve `FastSession.pending["ax:"+query_id]`**，绝不靠“下一个到的 `ax.elements`”盲猜配对；主动推送的 `ax.elements`（无 `query_id`）只更新对应视图缓存，不会误触发 RPC future |

全通道 UIA 查询与重读**只有上述 `ax.query`（请求）+ `ax.elements`（带 `query_id` 与可选 `ok`/`error` 的响应，或无 `query_id` 的主动推送）这一套 RPC**，不为不同调用方另起平行的查询消息类型。

#### C. 任务提交、控制与耳朵事件

| `type` | 方向 | `data` 字段 | 语义 |
|---|---|---|---|
| `fl.task.submit` | C→B | `request_id*: string`, `text*: string`（1..20,000 字符）, `mode?: "dry-run"|"background"|"drive"|"guide"`, `view_key?: uint`（默认 0）, `lock_view?: bool`（限定只在指定视图/窗口操作） | 用户在悬浮框打字或点击预设快捷任务提交。**Brain 内部直接调用 `coordinator.submit_user_input(text, source="text", request_id=..., view_key=...)`，与语音终态共用同一套合并/修订/任务分配逻辑，不绕过 `EarGate`** |
| `fl.task.accepted` | B→C | `request_id*: string`, `task_ids*: [int]`（1..20 个；普通任务恒为 1 个，仅当文本符合上游严格多行任务列表拆分 `tasks.queue.split` 时 >1）, `merged_into_existing*: bool`（合并进已有任务时为 true） | 受理回执 |
| `fl.task.control` | C→B | `task_id*: int`（`scope="all"` 或 `"foreground"` 时填 0）, `scope*: "task"|"foreground"|"all"`, `op*: "pause"|"resume"|"cancel"`, `reason?: string` | 本地 UI 按钮/快捷键显式控制任务；用户物理点击 Resume 按钮调 `op="resume"` 属于可信恢复操作（无需匹配语音词） |
| `task.updated` | B→C | `task_id*: int`, `target_id*: string`, `title*: string(≤120，脱敏)`, `state*: "queued"|"planning"|"executing"|"waiting_screen"|"waiting_user"|"paused"|"done"|"cancelled"|"failed"`, `pause_kind?: "user_takeover"|"pause"|"escape"|"confirm_unavailable"`, `progress_text*: string(≤160)`, `counts*: {done:int, skipped:int, failed:int}`, `resource_label*: string(≤80)` | 状态跃迁立即推；进度文字更新节流 ≤2Hz。`cancelled` 永不进入可恢复 `paused` |
| `fl.ptt.end` | C→B | `utterance_id*: string` | F8 松开时客户端发送（在发送 `fl.ptt.end` 前，同连接已发出的 `kind=2` PCM 帧因 WebSocket 有序性保证全部先于本消息到达大脑）；Python `LocalASR` 收到后立即冲刷当前识别流尾音频并产出 `source="ptt"`、`is_final=True` 的 `EarEvent` |

#### D. 前台租约（Lease）与确认协议（全部新增且完整列出）

前台租约由**客户端签发和强制执行**，大脑申请和持有对应资源锁：

| `type` | 方向 | `data` 字段 | 语义与硬规则 |
|---|---|---|---|
| `fl.lease.request` | B→C | `req_id*: string`（唯一 ID）, `view_key*: uint`, `timeout_ms*: uint`（100..1800）, `task_id*: uint`, `epoch*: uint`, `revision*: uint` | 大脑请求一张前台租约。**客户端在收到时立即做本地借用前检查**（鼠标静止 ≥60ms、键盘无输入 ≥200ms、无任何 `user_held` 键按住、当前非 `il_blocked`、当前无另一张活跃 lease）：满足则立即签发，不满足**立即（≤10ms）拒绝，不做长时间等待** |
| `fl.lease.reply` | C→B | `req_id*: string`, `granted*: bool`, `lease_id*: string`（`granted=false` 时为 `""`）, `hard_deadline_t*: number`（客户端单调时钟秒，lease 绝对硬死线；拒绝时填 `0`）, `reason*: string`（允许填 `""`） | 大脑 `pending["lease:"+req_id]` 解析（大脑侧超时 200ms，超时当拒绝处理）。**签发时客户端计算 `hard_deadline_t = 当前客户端单调时钟 + (timeout_ms + 200ms)/1000`**；客户端从此刻起强制：超过 `hard_deadline_t` 绝不再为该 lease 注入任何新 OS 输入事件，且任何进行中的打字/拖拽必须最迟在 `hard_deadline_t` 前中止并释放按键归还光标 |
| `fl.lease.close` | B→C | `lease_id*: string`, `reason*: string` | 大脑要求提前关闭租约（用于改口/取消/大脑侧超时清理）：客户端立即停止该 lease 未注入步骤、中止当前打字/拖拽、释放该 lease 持有的全部键鼠并归还光标，完成后发送 `fl.lease.closed` |
| `fl.lease.closed` | C→B | `lease_id*: string`, `reason*: string` | **每个成功签发的 `lease_id` 在整个生命周期中有且仅有一条 `fl.lease.closed` 发给大脑**：在自然完成（该 lease 的命令终态回执已发出后、现场已恢复）或收到 `fl.lease.close` 清理完毕或到达 `hard_deadline_t` 强制回收时由客户端发送。客户端发完此消息后保证**该 lease 不可能再产生任何 OS 输入** |

- 默认每张前台 lease 只服务 **1 条 `WireFastCommand`**（`cmds` 数组长度 1）：因此一张 lease 对应一条命令的注入与 `fl.lease.closed`。
- **大脑何时释放 `("fg", target_id)` 资源锁**：必须同时满足以下二者之一才释放：
  1. 收到该 lease 对应命令的终态 `FastCommandResult`（该命令已在客户端给出终态）**且** 收到该 `lease_id` 的 `fl.lease.closed`（正常路径两者紧挨着到达）；
  2. 兜底路径：与客户端的 WebSocket 连接断开（客户端进程退出、崩溃或网络断开；客户端本地看门狗在 brain 失联 1.5s 或进程退出时已释放键鼠并终止 UIA helper 子进程）——锁立即释放并标记 target 离线。**大脑不实现“无确认超时放锁”**：若 WebSocket 仍连通但客户端迟迟不回 `fl.lease.closed`（超过 `timeout_ms + 600ms` 大脑本地余量），大脑先发 `fl.lease.close`（消息内已带 `reason`，见上表）并最多再等 500ms；仍未收到 `fl.lease.closed` 则由 `FastCoordinator` **主动关闭该客户端的 FastSession WebSocket**，从而进入上面的条件 2（连接断开）释放锁。放锁条件严格只有“收到 `fl.lease.closed`”或“该客户端 WS 断开”两条，不依赖任何跨机时钟换算（与 §8.5 第 1 条的锁释放规则完全一致）。
  - 把这条写死：**大脑对前台锁的释放只有两条路——`fl.lease.closed` 到达，或主动断开对应客户端 WebSocket（触发客户端断线看门狗释放一切输入）。** 杜绝一切时钟偏移争议。

确认相关消息（全部由 `ConfirmBroker` 协调，与具体执行 `FastSession` 的 `pending` 解耦）：

| `type` | 方向 | `data` 字段 | 语义 |
|---|---|---|---|
| `fl.confirm.begin` | B→C（发往**实际要执行该命令的那台目标机器会话**） | `confirm_id*: string`（UUID hex）, `task_id*: uint`, `epoch*: uint`, `revision*: uint`, `cmd_sha256*: string`（64 hex）, `timeout_s*: uint`（默认 35） | 在执行机上注册一张一次性确认票据，并记录当前客户端时刻为 `begin_t`；客户端此后严格统计并上报/本地检查本地静默期（见 §9.3）。客户端回 `fl.confirm.ready` 表示票据已登记 |
| `fl.confirm.ready` | C→B | `confirm_id*: string`, `registered*: bool`, `reason*: string` | `ConfirmBroker` 的 `pending["cready:"+confirm_id]` 凭此完成（超时 1s 当未就绪，取消确认） |
| `confirm.request` | B→C（发往**提供确认 UI 的会话**：操作者本机 `app` 会话，或执行机自己的会话） | `confirm_id*: string`, `cmd_id*: string`, `task_id*: uint`, `epoch*: uint`, `revision*: uint`, `view_key*: uint`, `channel*: string`, `element_table*: string`（无元素时 `""`）, `element_n*: uint`（无元素时 `0`）, `cmd_line*: string(≤512)`（将被执行的精确命令行文本）, `target_label*: string`（如 `"本机"` 或 `"[VM: vm-01]"`）, `summary*: string(≤600，不含密码)`（人类可读说明）, `payload_sha256*: string`（与 `fl.confirm.begin.cmd_sha256` 完全相同）, `risk_reason*: string(≤300)`, `countdown_s*: uint`（默认 30，范围 10..60）, `context_jpeg_b64?: string`（可选，执行机最近一帧或目标区域 JPEG base64，总长度 ≤1.5 MB，供操作者看清远端屏幕上下文，已涂黑密码管理器） | 弹可信确认窗。提供 UI 的客户端从本消息直接取齐 8 个哈希输入字段（`channel`、`cmd_line` 的 sha256、`epoch`、`revision`、`task_id`、`view_key`、`element_table`→`table`、`element_n`→`n`）本地重算 `cmd_sha256`，断言等于 `payload_sha256`（规范序列化规则见 §9.3）后才允许用户点允许；无 UI 的客户端必须立刻回 `approved=false` |
| `confirm.reply` | C→B（**必须由收到对应 `confirm.request` 的那一条会话发回**） | `confirm_id*: string`, `approved*: bool` | `ConfirmBroker` 查 `entry = self.user_pending.get(confirm_id)`；仅当 `entry` 存在且 `entry.origin_session is session`（**会话身份严格匹配，跨会话伪造或错会话的 reply 直接丢弃并记安全日志**）时，从 `user_pending` 删除该 `confirm_id` 并 `entry.future.set_result(entry if approved_bool(approved) else None)`（把 `bool(approved) is True` 连同批准上下文一并存入 entry 的 `approved` 字段再 resolve，返回给 `FastGate.ask` 的是 `bool`）。已超时/已撤回（`user_pending` 中无此 `confirm_id`）的迟到 reply 幂等忽略 |
| `confirm.withdraw` | B→C（发往当前展示该确认卡的 UI 会话） | `confirm_id*: string`, `reason*: string` | 改口/任务取消/Esc/超时前撤销确认卡：客户端立即关闭对应 `confirm_id` 窗口（若开着），并回发 `confirm.reply {confirm_id, approved:false}` 使大脑 future 尽快闭合（重复 reply 幂等忽略） |

确认状态闭合规则：
- `ConfirmBroker`（每 `FastLaneHub` 一个实例）内部只维护两个核心容器，名字全文唯一：
  - `user_pending: dict[str, PendingUserConfirm]`（key 为 `confirm_id`）：`PendingUserConfirm` 为 dataclass，字段含 `origin_session: FastSession`（收确认卡的 UI 会话）、`exec_session: FastSession`（执行机会话）、`future: asyncio.Future`、`cmd_id: str`、`cmd_sha256: str`（即 `payload_sha256`）、`cmd_line: str`、`task_id: int`、`epoch: int`、`revision: int`、`approved: bool = False`。
  - `approved_tokens: dict[str, ApprovedConfirm]`（key 为 **`cmd_id`**，不是 `task_id`——每步 `cmd_id` 全局唯一，既满足单任务串行顺序，又绝不会因任何原因被同任务后续确认覆盖）：`ApprovedConfirm` 字段含 `confirm_id`、`cmd_id`、`cmd_sha256`（与 `payload_sha256` 同值）、`cmd_line`、`epoch`、`revision`、`view_key`、`channel`、`expire_t`（会话单调时钟秒，默认创建后 `min(30, countdown_s + 5)` 秒过期，过期自动清理）。
- `FastGate.ask` 调 `ConfirmBroker.request(...)`，返回 bool 给 `SafetyGate.finalize`：
  - `True` → 上游 `SafetyGate.finalize` 设 `v.confirmed=True`、`v.action="allow"` → `_flagged` 在 `args` 打上 `confirmed=True` → `FastWireSink.execute` 凭当前 `view_session.cmd_id` 从 `ConfirmBroker.approved_tokens` **取走（pop，单次消费）**对应的 `ApprovedConfirm`，校验其 `epoch`/`revision` 仍等于当前 `task.epoch`/`task.revision` 且未过 `expire_t`（不满足则不发命令、返回 `not_dispatched`），然后填入 `WireFastCommand.confirm_id = token.confirm_id`、`confirmed = True`、`payload_sha256 = token.cmd_sha256`。
  - `False`（超时/取消/拒绝/撤回/`frames_held` 触发）→ `SafetyGate.finalize` 把 `v.action` 置为 `deny`，步骤不执行。
  - 若已批准但在拿锁或下发前因 `epoch`/`revision` 已变、锁等待超时或任务取消而未能下发：`FastWireSink.execute` 在 `finally` 中对该 `confirm_id` 向 `exec_session` 发送一条 `computer.input.cancel(cancel_scope="cmd", cmd_ids=[cmd_id], min_valid_epoch=0, confirm_ids=[confirm_id])`（利用 `confirm_ids` 字段显式通知执行机作废该票据；客户端收到 `confirm_ids` 非空时立即从 `confirm_tickets` 删除列出的票据——此行为写入 §8.5/客户端取消处理规则）。此外客户端还有三道独立兜底：① 每次 bump `max_epoch`/`max_revision` 自动清除所有低于新代次的已登记未消费票据；② 票据到达自身 `timeout_s`（35s）未消费自动过期；③ 票据单次消费、消费即删。

### 7.5 命令、预览、取消与结果

| `type` | 方向 | `data` 字段 | 语义 |
|---|---|---|---|
| `computer.safety.started` | B→C | `cmd_id*: string`, `task_id*: uint`, `view_key*: uint`, `target?: {x:num, y:num, display:uint}`（JPEG 像素坐标目标，仅预览）, `frame_seq*: uint` | 预览目标（飞光标/框），**只画不点**。客户端按 `cmd_id` 维护并发预览字典（不同任务不同颜色），上限同时 24 个预览（超出挤掉最旧未激活预览） |
| `computer.safety.finished` | B→C | `cmd_id*: string`, `task_id?: uint`, `view_key?: uint`, `outcome?: "allow"|"confirm"|"block"`, `risk?: num|null`, `reason?: string|null`, `withdrawn?: bool` | 移除该 `cmd_id` 预览或结束确认提示；客户端不认识 `cmd_id` 时幂等忽略。**发送责任唯一无重复**：继承上游 `WireGate.finalize`（`server/dispatch.py:220-230`），它在 `gate.finalize` 时会发一次 `computer.safety.finished`（`outcome` 为 `"block"`（deny）/`"allow"`/`"confirm"`，经 `SessionView.emit` 自动补上 `task_id`/`view_key` 并从 `previews_opened` 集合移除该 `cmd_id`）；`step_loop` 只在 `_dispatch` 结束后对本步仍残留在 `previews_opened` 中的 `cmd_id`（即被 `refuses` 或 draw/stroke 预检提前拦截、从未走到 `finalize` 的情况）补发一条带 `withdrawn=True` 的 `finished`。与上游 `SessionBrain._dispatch` 的 `finally` 预览撤回模式（`dispatch.py:917-922`）一致 |
| `computer.commands` | B→C | `cmds*: [WireFastCommand]`（FastLane 每次发 **1 条**元素进数组，数组 schema `minItems:1, maxItems:1`——简单直接，客户端单条处理） | 下发一条待执行命令 |
| `computer.input.cancel` | B→C | `cancel_scope*: "task"|"cmd"`, `task_id?: uint`（`task` 时必填）, `cmd_ids?: [string]`（`cmd` 时给要取消的具体命令）, `min_valid_epoch*: uint`（最低合法 epoch floor，默认 0；客户端一律按 `max` 收敛：`max_epoch = max(max_epoch, msg.min_valid_epoch)`。传大脑递增后的新 `epoch` 即提升该任务代次并拦死旧代次在途命令；传 0 则只执行取消、不抬代次 floor）, `min_valid_revision?: uint`（默认 0，同样按 `max` 收敛）, `confirm_ids?: [string]`（需一并撤回确认卡的相关 `confirm_id`） | **立即取消并终止客户端队列中所有匹配且尚未注入完成的命令**（不仅取消排队项，也中止当前正在执行该 task 的打字循环/拖拽循环，5ms 片内检查到取消标志即停止并释放该任务持有的键鼠）。对幂等性：客户端 `max_epoch`/`max_revision` 按 `max` 单调取大，重复收到同一 cancel 或乱序收到旧 cancel 结果完全相同。取消触发的在途命令必须随后各回一条终态 `FastCommandResult`（`not_dispatched` 或 `partial`/`uncertain`），且对关联 lease 发 `fl.lease.closed`；对关联确认卡关闭并回 `confirm.reply approved:false` |
| `computer.command.results` | C→B | `results*: [FastCommandResult]`（1..16 条，允许批量与乱序） | 大脑逐条处理：`pending.pop(r["cmd_id"], None)` 若存在 future 则 `set_result(r)`（**只按该结果自带的 `cmd_id` 查 pending，绝不与单一全局 current cmd_id 比较**）；同时 `op_id` 交给 `TaskContext` 幂等账本登记 |
| `computer.input.nack` | C→B | `scope*: "user-input"|"escape"|"permission"`, `cmd_ids*: [string]`（受影响的活动命令 ID，可为空）, `released*: [string]`（客户端已释放的键名）, `namespace?: "foreground"|"uia"|"all"`（`user-input` 默认 `"foreground"`）, `user_input_seq*: uint`（触发本次接管的用户输入序号；用于大脑幂等去重） | 见 §8.4 分级处理 |
| `say` | B→C | `text*: string(≤600)`, `task_id?: uint`, `withdrawn?: bool` | 屏幕短文字卡片反馈（永不朗读，除非用户开了 TTS 且大脑另发 `voice_out`） |
| `say.partial` | B→C | `text*: string`, `task_id?: uint`, `withdrawn?: bool` | 可选流式文字显示（FastLane `reply` 工具一般一次性发完整 `say`，不依赖此消息） |
| `ink.draw` | B→C | `shape*: string`, `params*: object`, `color?: string`, `ttl_ms?: uint`, `task_id?: uint`, `view_key?: uint` | 画圈/框/箭头/标签（纯视觉标注，绝不发输入，不画在密码框区域上） |
| `draw.event` | C→B | `kind*: string`, `task_id?: uint` | 用户清除标注/关闭卡片事件 |
| `clock.report` | C→B / B→C（FastLane 主要用于 C→B 上报本地执行时钟） | `cmd_id*: string`, `obs?: num`, `disp?: num`, `app?: num|null`（沿用秒/毫秒字段在 schema description 写清单位：统一毫秒 `float`） | 性能遥测 |

#### `WireFastCommand`（`computer.commands.cmds` 元素，schema 固定字段）

所有下列字段都在 schema 中列出，除标注“可选”外均必填：

- `cmd_id: string`（≤24 字符，大脑在 `FastSession` 上用全局原子计数器分配，格式 `f"c_{serial:012d}"`，`serial` 从 1 开始单调递增，同一连接内唯一）。
- `op_id: string`（≤64 字符，幂等键，生成公式见 §8.6）。
- `task_id: integer`（≥1，取自上游 `Hub.task_ids` 进程级单调唯一分配器，永不复用）。
- `epoch: integer`（≥1）与 `revision: integer`（≥1）（均来自 Python `TaskContext` 当前值）。
- `lease_id: string`（`channel="foreground"` 且真实执行时为有效 `lease_id`；非前台或 dry-run 预览时为空字符串 `""`）。
- `confirm_id: string`（若该命令经用户显式确认批准，填对应的 `confirm_id`；否则为 `""`）。
- `channel: "foreground" | "uia" | "window_msg"`（必填；draw/guide 纯绘制命令通过 `ink.draw` 发送，不走 `computer.commands`——**简化约定：`computer.commands` 只承载会注入输入/打开程序的动作命令与 dry-run 模拟命令**，draw 与 say 分别走 `ink.draw`/`say`，客户端不会把 draw 当输入处理）。
  - 但上游 `Brain._dispatch` 处理 draw/`say`/`open`/`inspect`/`note`/`wait` 等 verb：在 `FastWireSink.execute` 与 `FastTaskBrain` 中按 verb 分流：
    - draw verbs（`draw.ALL_DRAW_VERBS`）→ 在 `FastWireSink.execute` 内部转换为 `ink.draw` 消息发给客户端并返回 `ExecResult(error=None)`（`observed via overlay`），**不构造 `computer.commands`**；客户端只渲染标注不入输入。
    - `say` → 在 `FastWireSink.execute` 内发 `say(text=cmd.args["text"], task_id=..., view_key=...)` 消息并返回 `ExecResult(cmd, error=None, posted_t=clock.now())`（不拿输入资源锁、不发 `computer.commands`；`parse_line` 动词表无 `answer`，不产生 `answer`）。
    - `note` → 流经 `_dispatch` → `FastWireSink.execute` 对 `note` 直接返回本地成功 `ExecResult`（不发任何客户端消息、不拿锁），随后上游 `_dispatch` 在 `res.error is None` 分支自行调 `self.tasks.note_for(note_task_id, cmd.args["text"])`（`loop.py:2632-2633`）；构造 `Brain` 时传真实 `TaskStore` 实例（每任务独立一个 `TaskStore` 隔离任务列表）。
    - `inspect` → 上游 `Brain._dispatch` 第 2412 行已调用 `self._inspect(cmd, frame)` 从传入的 basis `frame` JPEG 裁剪并存入 `self.extra_images`（`loop.py:2787-2810`）；`FastWireSink.execute` 对 `inspect` 只返回本地成功 `ExecResult`，不发远端命令、不拿锁。微批结束把新增 `extra_images` 作为下一轮主 lane `input_image` 附上。
    - `wait`（HTTP `wait MS`）与 `act` 的 `pause` → **在生产者入队前拦截为 `LocalPause(ms=min(max(0, ms), 500))` 队列项，绝不进入 `_plan`/`_dispatch`/`FastWireSink`**：消费者在不持任何资源锁下 `await asyncio.sleep(ms / 1000)`（可被取消事件立即唤醒）并写一条本地回执。若因防御兜底有 `wait` 漏入 `FastWireSink.execute`，同样本地短睡 ≤500ms 返回成功。
    - `done`（HTTP `done "..."`）→ 正常流经 `_plan`/`_dispatch`（上游在 `loop.py:2414` 记录 `self._done_summary = cmd.args["text"] or "done"`），`FastWireSink.execute` 对 `done` 返回本地成功 `ExecResult`（不发客户端消息）；消费者在 `_dispatch` 后检查 `b._done_summary` 非空则将任务置 `state="done"` 并结束本微批。`act` 的 `done` 工具不经过 `act.steps`，由工具分发器直接按 §10.3 第 7 条处理。
    - `open` → 走 `computer.commands`（`channel="foreground"`，客户端用 `ShellExecuteExW` 打开；`line` 用经 `as_sent` 展开后的 `cmd.raw`）。
    - 输入 verbs（`move`, `click`, `double`, `drag`, `scroll`, `type`, `press`, `el_press`, `el_type`, `el_focus`）→ `computer.commands`（`act` 工具只产生其中 `click`/`double`/`drag`/`scroll`/`type`/`press`/`el_press`/`el_type`；`move` 与 `el_focus` 仅 HTTP 白名单可产生；`point`/`point_at`/`el_point`/`hold`/`copy`/`task` 一律在入口处拒绝，永不进入 `_dispatch`）。
- `line: string`（**必填**，`minLength: 1, maxLength: 512`）：将被客户端 `lines::parse` 解析并执行的精确命令行文本，取 `_dispatch` 内经 `as_sent`（`open` 裸域名展开为 https 链接）规范化、再由 `_flagged` 标记参数后的 **`cmd.raw`**（`_flagged` 只改 `args` 不改 `raw`，因此 `line` 不含 `confirmed` 字样）。元素命令形如 `press #5`、`type #5 "..."`（其中的 `#N` 必须与 `element.n` 完全一致，客户端核对二者相等，不一致拒 `bad_command: element id differs from the table reference`，与上游 `session.rs:879-881` 一致）；坐标/按键命令形如 `click 640 360`、`click 640 360 right`、`double 640 360`、`scroll 640 360 0 360`、`drag 10 20 200 220`、`type "你好"`、`press ctrl+s`、`open "https://..."`。
- `mode: "dry-run" | "background" | "drive"`（`channel="foreground"` 时为 `"drive"`（dry-run 任务为 `"dry-run"`）；`channel in ("uia","window_msg")` 时为 `"background"`（dry-run 为 `"dry-run"`）。仅作通道标签，客户端用自己的准入矩阵核验，不调用上游 `check_mode` 的 `cmd.mode == session_mode` 相等限制）。
- `view_key: uint`（该 `FastSession` 内已注册的有效视图）。
- `frame_seq: uint`（规划 basis 帧在该视图的序号）。
- `captured_after_t: num`（要求执行时本地最新帧采集时刻不早于该客户端时刻；用于防在旧画面上盲输入，精确到客户端单调时钟秒；对纯 UIA pattern 元素命令客户端可在最新 UIA 重读有效时放宽到拓扑未变）。
- `target: {x:num, y:num, display:uint}`（可选；仅坐标辅助与预览展示。客户端真正执行的坐标一律用 `lines::parse(line)` 得到的参数经 `plan::plan` 配合 `frame_seq` 对应的 basis 帧 `Mapping` 换算，忽略 `target` 覆盖 `line`——与上游 `session.rs:667,687-701` 行为一致）。
- `element: {table:string, n:uint}`（可选；元素命令必须带，`n >= 1`）。由 `FastWireSink` 按上游 `dispatch.py:386` 同构构造：`{"table": cmd.args["table"], "n": cmd.args["el"]}`（**注意 Python `Command.args` 中：`args["el"]` 才是元素编号 int，`args["table"]` 是表 ID 字符串，而 `args["element"]` 是整张元素属性 dict**——绝不写 `args["element"]["n"]`）。若 `cmd.args.get("table")` 为 None 或 `cmd.args.get("el")` 不是 ≥1 的整数，`FastWireSink` 本地返回 `not_dispatched`（`error="bad_element_ref: ..."`，0 网络下发）。客户端按 `table` 在本地表缓存查找 `n` 并重读 UIA 核验（见 §8.5）。
- `pid: uint | null`（必填字段，可空：目标进程 PID；`uia`/`window_msg` 通道必须为非空整数且与 `element` 的 `fl_meta.el_proc` 或 view 绑定 `pid` 一致；`foreground` 像素命令可空表示取点下窗口进程，键盘前台输入填预期目标 PID 供客户端核对前台）。
- `pid_start: uint | null`（必填字段，可空：目标进程创建 FILETIME uint64；`pid` 非空且为 `uia`/`window_msg` 时必填非空）。
- `ax_only: boolean`（**由 `FastWireSink` 按 `channel` 显式赋值，不盲抄 `_flagged` 写入 `args["ax_only"]` 的 `verdict.fast` 标记**：`channel=="uia"` 时恒为 `true`——只能用 UIA pattern 完成，绝不退化为像素点击或键盘注入；`foreground`/`window_msg` 通道恒为 `false`。说明：上游 `_flagged` 在 `verdict.fast=True` 时会给 `args["ax_only"]` 置 true，那本来是配合 `ELEMENT_REF_VERBS` 的 fast path 标志；在 FastLane 中我们的路由已在 `_dispatch` 前决定 `channel`，因此传输层以 `channel` 为准，保证前台命令语义不被篡改）。当 `element` 存在且 `channel="foreground"` 时：客户端用本地最新 UIA 重读该元素矩形并核对未变化后，对 `el_press`/`el_focus` 在 lease 内以鼠标左键单击元素中心（或仅聚焦），对 `el_type` 先聚焦该元素（非密码）再用快速 SendInput 输入文本（全程 `ax_only=false`，不动 UIA Invoke/SetValue）；当 `element` 存在且 `channel="uia"` 时，客户端用 UIA helper 按 `plan_act` 对应语义执行 pattern。
- `confirmed: boolean`（**仅当上游 `_flagged` 因 `verdict.confirmed=True` 设置了 `confirmed` 时才为 `true`**；普通 `allow` 恒为 `false`）。
- `payload_sha256: string`（`confirmed=true` 时为 `fl.confirm.begin.cmd_sha256`；`confirmed=false` 时为空字符串 `""`）。
- `timeout_ms: integer`（范围 **100–1800**，默认按 §8.5 公式计算；客户端在此超时前必须完成或中止，且前台还受 lease `hard_deadline_t` 双重约束）。
- `settle_hint: "none" | "fast" | "normal" | "patient"`（给大脑步间锁外 settle 的提示档位，客户端可不据此等待）。

#### `FastCommandResult`（`computer.command.results.results` 元素）

字段（除 `error/observed` 可选外均必填）：

- `cmd_id: string`, `op_id: string`, `task_id: uint`。
- `ok: boolean`（`outcome` 为 `executed` 或 `already_satisfied` 时为 true；其余为 false；若 `partial` 部分注入成功也 `ok=false` 让大脑进入谨慎分支）。
- `at: number`（客户端单调时钟秒；OS 注入最后事件时刻，未注入填拒绝时刻）。
- `outcome: "executed" | "already_satisfied" | "not_dispatched" | "partial" | "uncertain"`（严格定义如下，客户端执行器与大脑 `step_loop` 共同遵守）：
  - `not_dispatched`：**客户端保证 0 个 OS 输入事件到达目标应用**（若在 `uia` helper 路径，必须是 helper 未发 `started` 标记，或客户端已确认未执行）；
  - `partial`：打字或拖拽做到一半中止，`typed_chars` 为实际已输入字符数（非打字动作为 0，拖拽另在 `observed` 记 `button_may_be_down` 但客户端已释放按钮）；
  - `uncertain`：已进入 COM/UIA 调用或 OS 注入后超时未确认完成（如 helper 已发 `started` 后被超时杀死）。
- `typed_chars: integer`（≥0，非打字为 0）。
- `release_confirmed: boolean`（**客户端确认“本条命令后续不会再产生任何输入”**：普通命令完成/拒绝为 true；超时/取消时已杀掉对应 UIA helper 进程或前台 lease 已关闭才为 true）。**大脑对任何一条命令的 `ResourceKey` 锁只有在收到该命令终态 `FastCommandResult`（且 `release_confirmed=true`）或客户端断线后才释放。**
- `error: string`（可选；`ok=false` 时必填，格式 `"code: detail"`，code 不含冒号 ≤48 字符）。
- `verified: "yes" | "no" | "unknown"`（本地交付核验，如 SetValue 后 UIA 读回、前台 HWND 核对；不代表业务目标达成）。
- `observed: object`（可选，schema 允许任意键但限制 JSON 深度 ≤4 且序列化 ≤4 KB；记录 `via`、前台是否变化、`open` 类型 `opened`（`"app"|"folder"|"url"`）、读回文本长度等非敏感信息）。

---

## 8. 并发模型、资源锁与前台微租用

### 8.1 核心对象关系

- `FastLaneHub`（每 Python brain 进程 1 个）：
  - 持有 `sessions`（FastSession 集）、`targets: dict[str, DesktopTargetCtx]`（key 为 `"local"`、`"worker:<name>"`）。
  - 持有 `ConfirmBroker`（全 FastLane 共享，确认回执强制验证来源会话）。
  - 持有 `ActuationBroker`（管理本机 `local` 桌面的 `~/.freefall/acting.lock` 文件锁：首次有 `local` 真实执行任务获准执行时获取并持有打开的文件句柄；最后一个真实任务结束且空闲超过 30s、或大脑关闭时释放。外部 `freefall run --live` 或第二个 Freefall 进程在此期间尝试获取 `acting.lock` 会按上游规则收到 `AgentActing` 拒绝——**保留公开 #63 防自繁殖防线**；若外部 Freefall 已先持有该锁，Broker 获取失败，FastLane 的 `local` 真实执行拒绝进入并报“另一个 Freefall 正在控制电脑”，绝不相争）。
- `DesktopTargetCtx`（每个 `target_id` 一个）：
  - 绑定唯一在线 `FastSession`（1:1）、`ResourceLockManager`、当前活动任务集 `tasks: dict[int, TaskContext]`、用户输入追踪 `last_user_input_seq` / `last_takeover_user_seq`（按 `user_input_seq` 对接管去重）、预算 `BudgetLedger`、全局前台公平队列状态。
- `TaskContext`（每个任务 1 个，跨多次 VLM 轮次存活）：
  - `task_id`（取自上游 `Hub.task_ids`，全局永不重复）、`target_id`、`session: FastSession`（固定执行通道）、`view_session: SessionView`（**该任务专属的 `s` 门面对象**，1:1 终身绑定本任务，绝不与其他任务共享）。
  - `state`、`pause_kind`、`resumable`、`origin`、`root_utterance_id`（可空）、`voice_text_snapshot`（本句语音累计完整文本）、`extra_text_inputs: list[str]`（后续追加的文本/补充段）、`effective_text`（= voice 或 text 主文本 + 追加补充拼接后的完整目标说明，作为 `b.task` 和 gate `request` 来源；其中**只有直接来自用户语音转写/打字的文字**进入 `request` 与 `task` 供 `system_check` 使用，屏幕抓来的字绝不拼进去）、`planned_against_text`（最近一次 VLM 规划实际看到的文本）。
  - `revision: int`（初始 1，意图文本发生有效修订时 +1）、`epoch: int`（初始 1，取消未执行动作/硬停/改向/用户接管时 +1）。**Python `TaskContext` 是这两个值的唯一递增来源，Rust 端从不自行计算新 epoch 值。**
  - 持久 `gate: FastGate`（跨微批轮次复用同一实例，`held` / `typed_line` / `typed_in_task` / `confirmations` 保持连续）、`commit_log: list[ReceiptEntry]`（**只追加不修改**，每条带任务内单调 `receipt_seq` 1..N、`op_id`、脱敏描述、`outcome`、时刻）、`notes: list[str]`、`budget` 引用、`cancel_event`/`wake_event` 等 asyncio 原语、`lease_active` 引用。

### 8.2 `SessionView`（提供给上游组件的 `s` 门面，每任务独立）

`SessionView` 不是 `Session` 子类（避免复制 `Session.__init__` 的 150 个上游单会话字段），而是按上游代码实际访问接口实现的小型门面类（约 250 行，带 `test_session_view_contract.py` 契约测试逐一断言属性/方法存在与类型）。向 `FastGate(WireGate)`（只读上述属性）与 `FastWireSink`/`FastTaskBrain` 适配层提供：

- 基础属性：
  - `cfg`：**上游 server 端 `Config` 实例**（`freefall.config.Config`，直接用 `FastSession.cfg` 同一实例，含 `risk_threshold`/`risk_timeout_s`/`risk_check`/`risk_fast_path`，供 `WireGate.__init__`（`server/dispatch.py:146-155`）读取）。**严禁把 `BrainConfig` 放到 `SessionView.cfg`**；`BrainConfig` 通过 `Brain(config=...)` 参数单独传给 `FastTaskBrain` 实例（`self.cfg` 在 `Brain` 与 `WireGate` 上不是同一个对象）。
  - `view_key`（本任务绑定的视图编号，整型，固定不变）、`clock`（`FastSession` 共享的上游 `SessionClock` 实例，秒）、`platform="windows"`、`capabilities`（引用所属 `FastSession.capabilities`）、`local=False`、`private_capture`（bool）、`confirmations`（bool，构造 `FastGate` 时读取，决定 `gate.confirmations`）、`private_capture` 等只读项。
  - `mode`：任务当前步的 effective 标签（构造 `FastGate` 前固定为任务 base mode 标签以决定 `gate.live = (base_mode != "dry-run")`——`WireGate.__init__` 只在 `__init__` 读一次 `session.mode` 算 `live`，之后修改 `view_session.mode` 不会改变 `gate.live`，符合预期；消费循环每步在调 `_dispatch` 前同步更新 `view_session.mode = route.mode_label`）。
  - `target_app`：任务目标应用名或 `None`（`WireGate.target_app()` 经 `getattr(self.s, "target_app", None)` 读取，`dispatch.py:161-164`）。
  - `held`：**持久 `set[str]`**（存于 `task.held_ref`），创建 `FastGate` 前先建它并赋给 `SessionView.held`，使上游 `WireGate.__init__` 的 `self.held = session.held`（`dispatch.py:158`）把 `gate.held` 直接绑定到同一个 set 对象，跨微批连续。
  - `typed_line`：**必须是 `freefall.safety.gate.TypedLine` 实例，绝不能是 `str`**（关键源码约束）：上游 `SafetyGate.__init__` 第 2720 行 `self.line = TypedLine()`（dataclass，字段 `text: str`、`overflow: bool`，`gate.py:1808-1813`），而 `typed_line` 与 `typed_overflow` 是读写 `self.line.text` / `self.line.overflow` 的 `@property`（`gate.py:2728-2742`）；随后 `WireGate.__init__` 第 159 行 `self.line = session.typed_line` 会用 `session.typed_line` **覆盖 `self.line` 属性本身**！若这里传 `str`，后续 `gate.typed_line` 读 `self.line.text` 立即抛 `AttributeError: 'str' object has no attribute 'text'`。正确做法：每个 `TaskContext` 创建时建一个持久 `task.typed_line_ref = TypedLine()` 赋给 `SessionView.typed_line`，使 `gate.line` 绑定到该对象并在跨微批间共享同一份文本/溢出记录。**修改行缓存一律使用 `gate.typed_line = ...` 或 `gate.typed_overflow = ...`（走 property setter）或 `b._restore_gate(...)`，绝不给 `session_view.typed_line` 重新赋字符串！**
  - `state`（以及 `state_t`）：`SessionView` 上以 `@property` 实现，直接返回所属 `FastSession.state` 与 `FastSession.state_t`（桌面级实时镜像，非任务私有副本）。返回的 `state` 字典内容遵循上游 `client.state` 结构（`held` 等键），具体规则：
    - `held`：当视图最新 `client.state` 正常且 `held_unknown` 为假时放规范化后的 `list[str]`；**当 `held_unknown=True` 或客户端从未上报过 `held` 时，故意在 `state` 中把 `held` 设为 `None`**——上游 `WireGate.reported_held`（`dispatch.py:173-175`）判断 `not isinstance(names, list) or not all(isinstance(k, str) for k in names)` 时自动返回全部修饰键集合（`MODIFIER_KEYS`），从而**原生 fail-closed**，无需我们重写 `reported_held`！
    - 另含 `frontmost_app`、`frontmost_bundle`、`ax_focus`（`dict` 或 `None`）。
  - `state_t`、`focus_moved_t`、`focus_moved_serial`、`last_sent_serial`、`serial`（最近从全局发号器取得的整数 serial）、`cmd_id`（本任务当前正在 `_dispatch` 的命令 ID，格式 `f"c_{serial:012d}"`——与上游 `_cmd_serial`（`dispatch.py:499-503`，解析 `"c_"` 后数字、总长 ≤24）100% 兼容）、`sent_cmd_id`（本任务最近已发出的 `cmd_id`）。
  - `current_route`：当前正在 `_dispatch` 这一步的 `RouteResult`（消费循环每步在调 `Brain._dispatch` 前设置，含 `.channel`、`.effective_mode`、`.mode_label`、`.pid`、`.pid_start`、`.timeout_ms`、`.settle_hint`）。因同任务消费者严格串行，确认阶段（`FastGate.ask` 在其间被调）读取 `self.s.current_route.channel` 永远等于本步将要下发的 `WireFastCommand.channel`。
  - 任务本地集合 `previews_opened: set[str]`（存于 `TaskContext`，`SessionView` 持有其引用，供预览收尾去重）。
- `elements`：指向当前视图在 `FastSession` 中对应的 **`elements.ElementStore`** 实例（上游原生类；按 `view_key` 存储，切换视图时更新引用；每次 VLM basis 帧对应 table 随帧推送或 `unchanged` 推进 `frame_seq`）。
- 方法委托：
  - `next_cmd()`：调用底层 `FastSession.next_cmd_id()` 原子递增 `FastSession.serial` 得 `(serial, cmd_id)`，同时更新自身 `self.serial`、`self.cmd_id` 并返回。
  - `async def emit(self, kind, **data)`：若 `kind == "computer.safety.finished"`，先从 `self.previews_opened` 中 `discard(data.get("cmd_id"))`，并自动补齐 `data.setdefault("task_id", self.task_id)`、`data.setdefault("view_key", self.view_key)`（`task_id`/`view_key` 已在 §7.5 该消息 schema 中声明为可选字段）；其他消息仅在 FastLane schema 已声明 `task_id` 字段时补 `task_id`。最终委托 `FastSession.send_json(kind, **data)`（走单写者 `send_lock` 发送带新 envelope `id` 的 JSON，`additionalProperties:false` 下绝不附带未声明字段）。
  - `async def request(self, key, kind, timeout, **data)`：委托 `FastSession.request_pend(key, kind, timeout, **data)`（严格使用上面的 `pending` 关联键空间表；发 `computer.commands` 时 `key` 传当前 `view_session.cmd_id`）。
  - `confirm_via_broker(...)`：供 `FastGate.ask` 调用。
  - `async def label(self, value)`：定义为 `async` 协程方法（兼容上游任何 `await s.label(...)` 调用），仅更新本任务 `TaskContext.progress_text` 并节流推送 `task.updated`；**绝不触碰 `held` 或 `gate.held`**（上游 `Session.label` 在 `"Paused"/"Listening"` 分支会 `self.held.clear()`，我们绕开它）。
  - `validate_mode(m)`：按本任务被客户端授予的权限上限核验（不调用 `check_mode` 的单会话相等规则）。
  - `frame_hold(frame)`：返回当前 `frames_held` 状态或该 basis 帧之后的 hold 代次不匹配信息（与上游 `Session.frame_hold` 同语义：`frames_held` 非空时返回原因；或 basis 帧 `hold_generation` 落后当前代次且未收到恢复后的新帧时返回 held 提示）。
  - `ring`：指向该 `view_key` 的 `FrameRing`（上游 `capture/ring.py` 的 `FrameRing` 类实例，按 `view_key` 每个一份；推入的 `Frame.t` 为客户端帧 `ts` 经会话偏移映射后的大脑单调时钟时间，或直接用统一会话时钟——规定 `Frame.t` 存映射后的大脑单调秒，且把原始客户端采集秒保存在 `frame.meta["client_ts"]` 供和客户端回执 `at` 做同一客户端时钟域比较！上游 `client_to_session`（`dispatch.py:612`）本来就处理客户端 `at` 换算——检查其用法保持 `Frame` 的 `meta` 与 `at` 时钟一致，由 `test_clock_alignment` 测试保证）。
  - `window_query()`：向 `FastSession` 发 `ax.query`（`windows_only=True`）并返回解析后的窗口矩形信息（供 `Brain.target_windows` 等参考；若无需 replan watch 可不调用）。
  - `publish_tasks()`：节流推送 `task.updated`。
  - `scripted_ok(mode, provider)`：沿用上游规则（`fake:demo` 只允许 dry-run/guide，不允许真实注入）。

### 8.3 `FastTaskBrain`（继承 `brain.loop.Brain`）与微批执行循环

- **类声明**：`class FastTaskBrain(Brain): stops_on_refused_line = False`。
- **微批前置准备（每个 `act` 微批或 HTTP 行流回合开始、任何 `_plan` 调用之前同步完成）**：
  1. **先取本微批 basis 元素表**：`table = await view_state.element_store.wait_for(basis_frame.seq, basis_frame.width, basis_frame.height, timeout=0.08)`（最多等 80ms 拿到 `frame_seq >= basis_frame.seq` 的 `ElementTable`，或尺寸匹配的最新表——上游 `wait_for` 末尾返回 `for_frame(width, height)`，即尺寸一致但 `frame_seq` 可能略旧的表或 `None`；是否过期由 `_table_blind` 判断）。**把 `table` 存为微批固定局部变量 `basis_table`，整批 `_plan`、`assess`、`parse_line(elements=...)` 都用这一张表**，使入队顺序推进的焦点/命中假设在同一元素快照上自洽（这也正是上游 `_turn` 回合开始设一次 `self.table` 的语义，`loop.py:2921`）。注意 `b.table` 必须在此刻就设置好（见第 4 步），**绝不可留到消费循环才设置**——否则生产者调 `b._plan(cmd)` 时 `self.table` 还是 `None`，`_gate_hits` 全返回空、`_table_blind` 全部报 blind！
  2. **创建本微批独立的 `FastWireSink` 实例**：`class FastWireSink(Executor)` 直接继承上游 `freefall.act.executor.Executor`（`act/executor.py:47`，**不继承 `WireSink`**，避开 `WireSink.__init__` 的单会话回调与 `WireSink.execute` 的旧单会话协议耦合）：
     - `__init__` 调 `super().__init__(backend=_BackendLimits(max_type_chars=MAX_TYPE_CHUNK), clock=session_clock, killswitch=KillSwitch(), live=(task.base_mode != "dry-run"))`（`Executor.__init__` 签名 `(backend, clock, killswitch=None, live=False)`，`act/executor.py:48-58`：自动创建 `self.killswitch`（若未传则新建，我们显式传一个新 `KillSwitch()` 确保每微批独立）和 `self.held = HeldState()`；`backend` 是只有 `max_type_chars = 100` 属性的轻量 shim 对象——`Brain._type_too_long` 只读 `self.executor.backend.max_type_chars`（`loop.py:1340`），我们的 `execute` 从不调用 `backend` 的 OS 注入方法，注入全部由远端 `winlive` 客户端执行）。
     - 实例属性：`self.s = view_session`、`self.route_ctx = route_ctx_ref`（按当前消费步指向本步 `route` 结果）、`self.last_step_record: StepRecord | None = None`、`self.release_all` 同步方法（签名 `def release_all(self) -> list:`，内部用 `asyncio.create_task(self._emergency_release())` 调度尽力释放并返回 `[]`——上游 `Brain.run` 异常路径会调 `self.executor.release_all()`（`loop.py:4467`），虽然我们不调 `run()`，仍按签名备齐防基类钩子调用）。
     - `execute(self, cmd, frame)` 每次进入**第一件事是把 `self.last_step_record` 重置为本步新记录**（绑定当前 `view_session.cmd_id`，防上一微批/上一步残留），随后按 §7.5 verb 分流表和 §8.4 资源锁规则执行，结束时把精确 `outcome`（`executed`/`already_satisfied`/`not_dispatched`/`partial`/`uncertain`）、客户端回执 `at`、`typed_chars`、释放状态写入该记录。`execute` 返回给 `_dispatch` 的 `ExecResult` 字段映射固定为：
       - `executed` / `already_satisfied`：`ExecResult(cmd, error=None, posted_t=session_clock.now(), posted_client_t=reply.get("at") if isinstance(reply.get("at"), (int, float)) else None)`（注意 `reply["at"]` 是**客户端时钟秒**，上游 `ExecResult.posted_client_t` 注释本就写明是 client clock——`act/executor.py:39`！）。
       - `not_dispatched`：`ExecResult(cmd, error=(reply_error if reply_error and ":" in reply_error else f"{reply_error or 'not_dispatched'}: not dispatched"))`——**绝不返回 `"stopped_before_send"` 或 `"sent_without_acknowledgement"` 常量字符串**（`STOPPED_BEFORE_SEND` 会触发 `_dispatch` 2504 行 `_skip_stopped` 提前 return，`NO_ACKNOWLEDGEMENT` 会走 2660 行“已发送无回执”分支）；普通错误文本会走 `_dispatch` 2647-2667 行 `res.error` 分支（自动 `_not_run(cmd)`、清 `gate.held` 中失败的 hold 键、往 `feedback` 写原因，且因 `stops_on_refused_line=False` 不触发 killswitch）。
       - `partial`：`ExecResult(cmd, error=f"partial_input: {detail} (typed_chars={typed_chars})")`。
       - `uncertain`：`ExecResult(cmd, error=NO_ACKNOWLEDGEMENT)`（从 `freefall.brain.loop` 导入 `NO_ACKNOWLEDGEMENT = "sent_without_acknowledgement"`，`loop.py:128`）——**主动复用上游现成的“sent, no acknowledgement: it may have run”语义**：`_dispatch` 2614 行 `_may_have_sent` 计入 `_sent` 发送账本、2619 行状态标为可能已运行、2660-2665 行自动给模型追加 `feedback`“was sent but the app did not acknowledge it, so it may have run. Check the screen before repeating it.”，同时 `stops_on_refused_line=False` 保证不会 kill 任务！
     - 本地分流 verbs（`draw.ALL_DRAW_VERBS` 发 `ink.draw`、`say` 发 `say`、`note`/`inspect`/`done` 返回本地成功）：都在 `execute` 里直接返回成功 `ExecResult` 且不获取任何 `ResourceKey` 资源锁（详见 §7.5 verb 分流表）。
  3. **创建本微批全新的 `FastTaskBrain(Brain)` 实例**（`class FastTaskBrain(Brain): stops_on_refused_line = False`），严格按上游 `Brain.__init__` 关键字参数构造（`loop.py:823-846`）：
     - `provider = _UnusedProvider()`：本地 5 行无依赖小类（`name = "fastlane"`、`coordinate_space = "pixels"`，`stream()` 被调用时 `raise RuntimeError("FastLane planner is external")`；不导入 `server.session` 避免拉起整个服务端模块，也绝不调用 `brain.run()`）。
     - `decider = task_decider`（来自上游 `get_decider` 或 `None`——`SafetyGate.__init__` 内置 `self.fallback = LocalDecider()`，`decider=None` 时走纯本地规则打分，`gate.py:2700`）。
     - `ring = view_state.ring`、`clock = session_clock`（与 `FastSession` 共享的 `SessionClock`）、`tasks = TaskStore()`（每任务独立 store 或任务内跨微批共享的 `task.task_store`）、`printer = lambda _: None`、`telemetry = None`（`_log` 在 `telemetry is None` 时自动 no-op，`loop.py:1088-1090`）、`pointer = None`（关闭 `point` 指针 lane）、`elements = view_state.element_store`（**这里传 `ElementStore`**，供 `Brain.reads_tables()` 读 `.received` 计数与 `ElementStore.wait_for` 使用；**注意区分：`parse_line`/`LineParser` 的 `elements=` 参数要传 `ElementTable`（有 `.get(n)` 和 `.table`），而 `Brain(elements=...)` 传 `ElementStore`**）。
     - `gate = task.gate`（**跨微批持久共享**的 `FastGate` 实例，`FastGate(WireGate)` 构造一次：`FastGate(view_session, task_decider)` 在任务创建时调 `super().__init__(view_session, task_decider)`，内部 `super().__init__` 传 `confirm=self.ask`，`FastGate` **只覆写 `async def ask(self, cmd, verdict)`** 走 `ConfirmBroker`（见 §9.3），其余 `finalize`、`reported_held`、`held_keys`、`mouse_held` 全部继承上游 `WireGate`/`SafetyGate` 原样不动；`task.gate.untasked` 保持默认 `False`）。
     - `executor = 上面新建的 FastWireSink`、`killswitch = executor.killswitch`（显式传入，虽然 `Brain.__init__` 918 行也会自动取 `executor.killswitch`）。
     - `config = BrainConfig(dry_run=(task.base_mode == "dry-run"), guide=False, platform="windows", app_client=True, background=False, private_drive=False, coordinate_space="pixels", max_turns=..., max_seconds=..., max_tokens=..., frames_per_turn=1, show_events=False, draw=("draw" in view_state.capabilities), draw_visible=("draw.visible" in view_state.capabilities))`（各字段名均已对照 `loop.py:340-391` 核实存在）。**其中 `app_client=True` 极其关键**：`Brain._finalize`（`loop.py:1978`）判断 `if confirm is None or self.cfg.app_client: return await self.gate.finalize(cmd, assessed)`——若误把 `app_client` 设成 `False`，`_finalize` 会改用 `_ask_terminal` 在服务端 stdin 上读键盘确认导致永久卡死！`coordinate_space` 固定 `"pixels"`，使 `b.space = "pixels"`（所有进入 `_plan` 的 `Command` 坐标统一为 basis JPEG 像素，DeepSeek `norm1000` 只在 `LineParser` 层转换，见 §10.4）。`background` 和 `private_drive` 初值 False，每步消费时按路由更新（见下）。
  4. **构造后立即显式初始化上游 `Brain.__init__` 不负责设置的字段（全部经源码核实）**：
     - `b.task = task.user_text`：**`Brain.__init__` 根本不创建 `self.task` 属性**（只在 `Brain.run` 的 `loop.py:4478` 赋值），而 `_dispatch` 的 `fast_path_fallback` 分支（`loop.py:2516` `f"Task: {self.task}"`）和 `table_proof.record_for(self).note(..., self.task)`（`loop.py:2605`）会直接读 `self.task`！不设会抛 `AttributeError`。
     - `b.table = basis_table`、`b._table_for = basis_frame.seq`：生产者调 `b._plan(cmd)` 前必须已就位。若 `basis_table` 为 None 或 `basis_table.frame_seq < basis_frame.seq`，上游 `_table_blind()`（`loop.py:1785-1792`）自动产生非空 `blind` 字符串传入 `gate.assess` → 触发安全门 `blind`/`unread` floor（fail closed）。
     - `b._turn_no = task.allocate_turn_no()`：`TaskContext` 持有一个从 1 开始、每微批递增的整数计数器（绝不回退为 0）。原因有二：① 上游 `_same_line_stuck` 开头 `self._turn_no < 1` 时直接返回 False（`loop.py:3360`）；② 跨微批保留 `_sent` 用 `b.carry_sends(prev_brain)`（`loop.py:3704-3707`），它把旧发送记录的轮次号重写为 `0`（`self._sent = [(0, key) for _, key in earlier._sent] + self._sent`），而 `_resend_verdict`（`loop.py:3717`）用 `t < self._turn_no` 判定“更早轮次已发送过”——`_turn_no >= 1` 时 `0 < _turn_no` 恒成立，跨微批防二次发送账本才真正生效！若任务持久账本是跨多个 `FastTaskBrain` 传递，`TaskContext.last_brain` 保存上一个微批的 brain 引用用于 `b.carry_sends(task.last_brain)`，微批结束后更新 `task.last_brain = b`。
     - `b._planned_held = set(task.gate.held)`、`b._plan_app_lost = True`：与上游 `SessionBrain.raw` 的初始化完全对齐（`dispatch.py:1281-1284`），使 `_plan` 用 `held = frozenset(self._planned_held)`（`loop.py:1642`）把前序轮次仍按住的修饰键正确计入后续快捷键的安全检查。
     - `b._step_start_t = session_clock.now()`（与 `dispatch.py:1276` 一致，供步间 settle 计时读取）。`_refused_turn`、`_turn_verbs`、`_turn_actions`、`_focus_at` 等字段在 `Brain.__init__` 中已全部初始化（`loop.py:894,1001,1020-1035`），且每微批新建实例天然清零、**不会把上一微批的 `_refused_turn=True` 泄漏到下一微批**（上游 `_refused_turn` 会让 `refuses` 跳过本回合后续所有非松键命令，`loop.py:1311-1327`）。

  5. **`FastTaskBrain` 覆写的小钩子（只适配远端客户端数据源，绝不放宽安全规则）**：
     - `acting(self)` → `return contextlib.nullcontext()`（双保险：即便有人误调 `run()` 也不抢全局 `acting.lock`；实际路径从不调用 `run()`）。
     - `client_focus()`：按上游 `SessionBrain.client_focus`（`dispatch.py:802-834`）同等逻辑读 `view_session.state.get("ax_focus")`：检查 `state_t >= focus_moved_t + FOCUS_REPORT_LAG_S`、`_cmd_serial(ax_focus.get("after_cmd"))` 在 `[view_session.focus_moved_serial, view_session.serial]` 范围内；返回 `{role, title, context?}` dict（密码焦点 `role="password"` 原样保留以触发 `always_ask` floor），不满足时效或 `ax_focus is None` 返回 `None`（基类 `client_focus()` 默认就是返回 `None`，返回 None 时 `_plan` 用计划焦点，未知焦点由 floor 强制询问——fail closed）。
     - `focus_due()` / `await_focus()`：移植上游 `SessionBrain`（`dispatch.py:836-870`）基于 `view_session.last_sent_serial` 与 `view_session.focus_moved_serial` 的逻辑（只在 `assessment is None` 分支才会走到 `_dispatch` 内的 `focus_due()`，我们正常路径都预传了 `assessment`，该钩子主要为防御兜底）。
     - `frontmost_app()` / `notes_app()` / `_reported_app()` / `front_bundle()` / `plan_app_now()`：读 `view_session` 状态（`frontmost_app`/`frontmost_bundle`/`target_app` 带 `after_cmd` 时效检查），与 `SessionBrain` 同逻辑薄移植。
     - `_note_focus_moved()`：先 `super()._note_focus_moved()`，再同步 `view_session.focus_moved_t = self._focus_moved_t` 与 `view_session.focus_moved_serial = view_session.serial`。
     - `_stopping(self)` → `(self.cancel_event.is_set() or self.interrupted.is_set() or self.killswitch.stopped) and not self._releasing`（其中 `self.cancel_event` 为任务取消事件在微批构造后绑定到 `b.cancel_event = task.cancel_event`；`Brain.__init__` 已建 `self.interrupted` 与 `self.killswitch`）。这样改口/取消/急停一旦触发，`_dispatch` 内部的 `_stopping()` 检查（`loop.py:2263,2482,2497`）会自动走基类 `_skip_stopped(cmd, timing, held, typed_state)`——上游 `_skip_stopped` 已内置回滚 `gate.held`/`typed_line`、清理 `_turn_actions`/`_planned_held`/mouse hold 与 `_not_run`（`loop.py:1942-1971`），无需我们重造！
     - `_posted_nothing(self, cmd, error)`：**用 `view_session.cmd_id`（不要用 `id(cmd)`！因为 `_flagged` 在需要加标记时用 `dataclasses.replace` 创建了新 `Command` 对象，`id` 会变，`loop.py:267`）** 查 `executor` 的本步记录：`last_step_record` 存在且 `last_step_record.outcome == "not_dispatched"` 时返回 `True`（客户端契约保证零 OS 输入），`partial`/`uncertain` 返回 `False`（保守）。
     - `_may_have_sent(self, cmd, error)`：`error == NO_ACKNOWLEDGEMENT`（或对应 `last_step_record.outcome in ("partial", "uncertain")`）返回 `True`，其余 `False`。
     - **不覆写 `refuses`**：基类 `Brain.refuses`（`loop.py:1302-1328`）自动检查 `cfg.background` 的全局快捷键禁用、`cfg.private_drive` 快捷键禁用和 `_type_too_long`（读 `executor.backend.max_type_chars = 100`）。注意两点：① 上游 `_type_too_long` 只检查 `cmd.verb == "type"`，**不检查 `el_type`（`type #N`）**，所以 `type #N` 长度必须由生产者分片器与入队断言保证（见下）；② `refuses` 返回 True 后 `_refuse` 会把 `_refused_turn` 置 True（`loop.py:1368`），使本微批后续非松键步骤也被跳过——本微批结束时该实例即被丢弃，不影响下一微批。
     - `password_manual_only` 特殊错误路径：① 大脑侧在入队前 `route.py` 命中密码打字直接本地生成 `password_manual_only` 结果、**不进 `_dispatch`**；② 若纯像素 `type` 在客户端执行前被客户端本地 UIA 焦点检测发现焦点落入密码框，客户端返回 `outcome="not_dispatched", error="password_manual_only: ..."`，`FastWireSink` 如实把它作为 `res.error` 返回。基类 `Brain._dispatch` 第 2547 行判断 `res.error.startswith(SECURE_FIELD)`（`SECURE_FIELD = "secure_field"`）：`"password_manual_only: ..."` **不匹配**该前缀，因此**绝不进入上游“确认后带 `confirmed=True` 重打密码”分支**，只走普通错误分支写入 `feedback` 与 `confirmed`（`loop.py:2647-2667`）。外层 `step_loop` 检测到本步错误码为 `password_manual_only`（读 `sink.last_step_record`）时，额外向 `b.feedback` 追加固定提示：“密码框需要用户本人手动输入密码，请不要尝试输入密码值；请用 reply 工具告诉用户输入密码后说继续。”并将任务状态置为 `waiting_user`（`pause_kind` 不设，`resumable=True`，等用户输完密码发话继续）。

- **`run_step_batch` 微批执行循环（替代 `SessionBrain.raw()`，全程不用全局文件锁）**：
  1. 输入：生产者共享输入源（WSS `act.steps` 增量解析器或 HTTP `LineParser` 流）产出的原始步骤流，以及微批开始时已固定好的 `basis_frame` 与 `basis_table`（§8.3 前置准备已用它们构造并初始化好 `b`）。
  2. **生产者（模型流读取侧，独立 task 运行，向 `asyncio.Queue` 放入队列项并写回执映射）**：
     - 按到达顺序处理每一个完整 step（`act` 单微批最多 8 个原始 step，第 9 个起直接标 `skipped: over batch cap` 写入回执不进队列；`act` 的 `pause` 与 HTTP 的 `wait MS` 转为 `LocalPause` 项直接入队，不走下面 `_plan`/`assess`）。
     - **打字切分与硬断言**：`type_text` 文本切成 ≤`MAX_TYPE_CHUNK`（100）字的片段，对每个片段 `c` 用 `parse_line(f"type {quote(c)}", width=basis_frame.width, height=basis_frame.height)` 生成 `type` `Command`；`type_element` 文本同样切成 ≤100 字片段，对每个片段 `c` 用 `parse_line(f"type #{n} {quote(c)}", width=..., height=..., elements=basis_table)` 生成 `el_type` `Command`（**`elements=basis_table` 必传，否则 `parse_line` 对 `type #n` 直接返回 `Rejected("no element table this turn")`**，`commands.py:345-346`！切分按 Unicode 字符边界，绝不拆开 `\r\n` 对或 UTF-16 代理对，优先在空格/标点后断行）。入队前对**每个** `Command` 做硬断言：若 `cmd.verb in ("type", "el_type") and len(cmd.args["text"]) > 100` → 直接拒绝该步标 `not_dispatched`（`type_chunk_internal_error`）并结束本微批入队（双保险防漏分片）。HTTP 后端模型自己写的 `type`/`type #N` 行不代切，超过 100 字直接判 `Rejected` 提示“每行不超过 80 字”（与上游“拒绝让模型拆行”原则一致，见 §10.4）。
     - **元素与动词预校验、路由判定**：其他 `act` 转换（§10.3 转换表）或 HTTP 行解析出的 `Command` 必须先 `isinstance(p, Command)`（`Rejected` 或 `None` 不进 `_dispatch`，写入错误回执并结束本微批后续入队）；检查 `verb` 在白名单内（`press`/`el_press`/`el_type`/`click`/`double`/`drag`/`scroll`/`move`/`type`/`open`/`say`/`note`/`done`/`inspect` 与允许的 draw verbs；`point`/`point_at`/`el_point`/`hold`/`copy`/`task` 一律拒绝）；若含 `#n` 元素命令检查 `n in basis_table.elements`。随后调 `pre_route = route(cmd, basis_table, view_state.table_meta, view_state.mode_ceiling)`：若 `pre_route.blocked`（拒路由或密码打字本地拦截），**直接入队 `RouteReject` 队列项**（消费者不调用 `_plan`/`_dispatch`，只写 `not_dispatched`/`password_manual_only` 回执并结束本微批剩余依赖项，见 §8.4），不产生 `Command` 入 `_plan`。
     - **按计划顺序同步调 `b._plan` 与并发 `assess`**：对通过预校验的 `cmd`（已分片、坐标已是 basis 像素），**立即同步**调用 `plan = b._plan(cmd)`（`loop.py:2420` 同款——顺序推进 `b._focus`、`b._pointer_at`、`b._planned_held`、`b._focus_at[id(cmd)]`），同时创建并发评估任务 `assessment = asyncio.create_task(b.gate.assess(cmd, basis_frame, f"Task: {b.task}\nRecent: {'; '.join(b.confirmed[-4:])}", **plan))`（`assess` 签名 `(cmd, frame=None, context="", under="", targets=(), held=(), allow_fast=True, app=None, screen=(), blind="", focus=(), request=None)`，`gate.py:3300-3314`，与 `_plan` 返回字典的 7 个键名完全一一对应！`assess` 只做规则与风险分、**绝不弹用户确认**，上游 docstring 明确保证 `Safe to run concurrently`）。把 `(cmd, assessment, plan, pre_route)` 放入 `asyncio.Queue`。
     - 未执行队列项的安全性质：`finalize` 只在上游 `_dispatch` 内调用；因此生产者调 `_plan` 只推进了 `b` 自己的“计划”字段（该 `b` 本微批后丢弃），**从未修改持久 `gate.held`/`gate.typed_line`/`gate._editor_lines`**（这些只在 `finalize` 里改）。所以消费侧因前一步失败而跳过未出队的 `(cmd, assessment, ...)` 时，只需 `assessment.cancel()`（若还没完成）并在 receipt 里如实标记 `skipped` 原因即可，gate 无需任何回滚——非常干净。
  3. **消费者（唯一单步派发循环，严格一次一条，与生产者并发启动）**：循环从 `asyncio.Queue` 取项：
     - 若为 `RouteReject` 项：按原因写入 `task.commit_log` 回执（`not_dispatched` 原因 `route_blocked`，或密码策略 `password_manual_only` + 手输提示；密码情形将任务转 `waiting_user`），把队列中其余未取出的项全部取消并标 `skipped` 写入回执，跳出循环。本微批到此结束，交回模型看新状态/提示。
     - 若为 `LocalPause(ms)` 项：不持锁 `await asyncio.sleep(ms / 1000)`（与 `task.cancel_event.wait()` 竞速，取消即提前醒），记一条本地回执后继续取下一项（若已取消则同样排空跳过并结束）。
     - 若是 `Command` 队列项 `(cmd, assessment, plan, route_res)`：
       - 先检查取消与代次：`task.cancel_event.is_set()` 或 `task.epoch != item_epoch` 或 `task.revision != item_revision`（生产者入队该项时记下当时的 `task.epoch`/`task.revision`）→ `assessment.cancel()`，剩余队列全部标 `skipped: superseded` 写回执，结束循环。
       - **顺序设置本步上下文**（此刻上一步 `_dispatch` 已彻底结束，同任务只有这一个消费者在改这些字段）：
         - `b.cancel_event = task.cancel_event`（`_stopping` 已绑定它）；
         - `b.cfg.background = (route_res.effective_mode == "background")`（决定 `refuses` 是否拒全局快捷键）；`b.cfg.private_drive = False`（V1 FastLane 不做单应用独占后台键鼠注入到非焦点窗口，后台走 UIA 不依赖此规则）；`view_session.mode = route_res.mode_label`（`"drive"` / `"background"` / `"dry-run"`，`route_res.mode_label` 与 §8.4 `WireFastCommand.mode` 一致）；`view_session.current_route = route_res` 与 `executor.route_ctx = route_res` 指向同一个 `RouteResult`（`FastGate.ask` 从 `view_session.current_route.channel` 读哈希 `channel` 字段，`FastWireSink` 从 `executor.route_ctx` 读下发 `channel`、目标 `pid`/`pid_start`、超时与 `settle_hint`，二者同源保证哈希与下发永不漂移）。`b.cfg.dry_run` 在微批内固定不变。
       - **分配本步唯一 `cmd_id` 与 `serial` 并发预览**：调用 `view_session.next_cmd()`（原子递增 `FastSession.serial`，令 `view_session.serial = 该值`、`view_session.cmd_id = f"c_{serial:012d}"`、`view_session.last_sent_serial` 暂不改）→ 发 `computer.safety.started`（字段 `cmd_id`、`task_id`、`view_key`、`frame_seq=basis_frame.seq`，若 `target(cmd, frame)` 有坐标附 `target`）并把该 `cmd_id` 加入 `task.previews_opened`（或 `SessionView.previews_opened` 同一 set）。
       - **捕获回滚前状态并构造 `ActionTiming`**：
         `held_before = set(task.gate.held)`，`typed_before = (task.gate.typed_line, task.gate.typed_overflow)`（与上游 `_dispatch` 2425-2426 行捕获方式逐字一致）；`t_now = session_clock.now()`，`timing = ActionTiming(turn=b._turn_no, index=cmd.index, command=cmd.raw, frame_t=basis_frame.t, line_start_t=timing_start_of_line_t, line_done_t=t_now, request_t=basis_frame.t)`（`ActionTiming` 字段见 `clock.py:52-67`，`line_start_t` 用生产者生成该步骤时记录的会话时钟时刻以反映真实流式延迟）。
       - **调用基类 `_dispatch` 并做预览兜底清理**：
         ```python
         send_cmd = as_sent(cmd, front=None)   # 从 freefall.server.dispatch 导入；open 裸域名展开为 https 链接，其余动词原样返回同一对象（保留 id(cmd) 使 _focus_at 等命中）
         try:
             await Brain._dispatch(b, send_cmd, timing, basis_frame, assessment, plan)
         finally:
             # WireGate.finalize 发出的 finished 已由 SessionView.emit 从 previews_opened 移除；
             # 若本步因 refuses 或 draw/stroke 预检未走到 finalize，这里兜底撤回预览（只发一次）
             for cid in list(task.previews_opened):
                 if cid in {view_session.cmd_id}:
                     await view_session.emit("computer.safety.finished", cmd_id=cid, outcome="block", withdrawn=True, reason="not finalized")
         ```
         显式写 `Brain._dispatch(b, ...)` 确保永远走 `brain/loop.py:2253` 基类实现（`FastTaskBrain` 直接继承 `Brain`，本就不会解析到 `SessionBrain._dispatch`）。`_dispatch` 内部严格按上游顺序执行：`refuses`（用刚设的 `cfg.background`）→ 重复守卫 → `await assessment`（已并发跑完或快跑完）→ `_secure_focus_asks`/`_resend_verdict`/`_blind_commit_verdict` → `_finalize`（调 `gate.finalize`：`WireGate.finalize` 先 `in_order_verdict`、发 `computer.safety.finished`（`SessionView.emit` 顺带 `previews_opened.discard`），再 `SafetyGate.finalize` 二次确认幂等检查后视情况调 `FastGate.ask` → `ConfirmBroker` 弹确认卡，批准则设 `v.confirmed=True`、`v.action="allow"`；非 deny 时更新 `gate.held`/`track_line`。**此阶段不持有任何 ResourceKey 资源锁、不占 lease！**）→ `_refocus`/`_still_in_front`（我们 `front_app` 构造参数未传默认为 `None`——注意 `Brain.__init__` 默认 `front_app=None`，而 `_refocus` 第一行 `if not self._refocus_due or self.front_app is None ...: return None`（`loop.py:2116`），所以安全 no-op；真正的前台焦点核验由客户端在 lease 内本地执行！）→ `_hold_for_start` → **`await self.executor.execute(_flagged(send_cmd, verdict), basis_frame)`**（`FastWireSink` 在这里才获取 `ResourceKey` 锁、申请 lease 并下发命令、等待终态回执后释放锁）→ `_dispatch` 末尾记录 `feedback`/`confirmed`/`_sent`/`timings`。
         若任务微批被 `cancel_event` 取消（改口/Esc），取消任务的取消监听协程同时调用 `b.interrupted.set()`（或直接 `task.cancel_event` 被 `_stopping` 读取），使 `_dispatch` 在确认窗等待或步前检查点走 `_skip_stopped` 回滚退出。
       - **每步结束后判定（释放锁与 lease 已完成）**：读 `rec = executor.last_step_record` 与 `timing.extra.get("verdict")`、`b._done_summary`：
         - 若 `timing.extra.get("verdict") == "deny"` 或（`timing.extra.get("repeat_skipped")`）：该步未执行（`_dispatch` 已自己调 `gate.finalize` 或 `_not_run` 处理回滚，**不要再用外层 `held_before` 覆盖**，以免撤销同微批上一步已合法执行的 held/行缓存变化——只可能 `held_before` 与当前差就是本步被拒绝的回滚，上游已处理）。记一条 `denied` 回执入 `commit_log`；因上游 `_refuse`/deny 后模型后续盲步骤往往基于未发生的画面，**默认结束本微批**（取消剩余队列项并如实回执 `skipped: prior step denied`），把完整反馈交给下一轮模型。软拒绝（`timing.extra.get("soft")` 为 True，如 draw 超限）可继续下一项。
         - 若 `b._done_summary` 非 None 且 `rec` 无错误：将任务状态置 `state="done"`（summary=`b._done_summary`），把已执行结果写入 `commit_log`，取消剩余队列，结束循环。
         - 若 `rec is not None` 且 `rec.outcome in ("executed", "already_satisfied")`：执行**锁外快速 settle**：在 `view_state.ring` 上等待采集时刻（客户端时钟 `f.meta["client_ts"]`）晚于 `rec.posted_client_t`（即回执里的 `at`；若 `posted_client_t` 为 None 则退化为等 `ring.changes > seq_at_dispatch_changes` 或短 sleep 30ms）的后续帧安静窗口：`fast`（quiet 40ms，上限 200ms）、`normal`（quiet 90ms，上限 450ms，默认）、`patient`（quiet 150ms，上限 1200ms，仅 `open`/提交类）、`none`（0ms）。若下一项已在 Queue 就绪且不是刚执行完 `open`，最多只按 `fast` 档短等。若到上限屏幕仍剧烈变化 → 剩余队列全部标 `skipped: screen still changing` 并结束本微批看新图。把 `ReceiptEntry`（`receipt_seq` 自增）记入 `task.commit_log`。随后继续下一项（若 `password_manual_only` 不可能在此分支出现）。
         - 若 `rec` 不存在但 `_dispatch` 提前返回且 `timing.extra.get("skipped") == "interrupted"`（例如 `_stopping()` 命中或客户端回了 `STOPPED_BEFORE_SEND`——我们正常不回它）：记 `not_dispatched`（`skipped: interrupted`）回执并结束本微批（gate 已由基类 `_skip_stopped` 回滚）。
         - 若 `rec.outcome == "not_dispatched"`：外层双保险调一次 `b._restore_gate(held_before, typed_before)`（`loop.py:1934-1940`，签名第二参数是 `(text, overflow)` 元组！恢复 `gate.held` 和 `gate.typed_line`/`typed_overflow`，因 `_restore_gate` 只动 gate 不碰 `_turn_no` 前状态）。若 `error` 以 `"password_manual_only"` 开头：写入提示 feedback、任务转 `waiting_user`；否则写 `not_dispatched` 精确错误回执。将剩余未执行队列全部标 `skipped: prior step not dispatched` 记入 receipt，结束本微批（`mouse_busy` 重试 800ms 已耗尽，说明用户持续占用，让模型改走 UIA 或稍后看屏）。
         - 若 `rec.outcome in ("partial", "uncertain")`：
           - 对 `partial`：`b._restore_gate(held_before, typed_before)`（把本步对 `held`/`typed_line` 的账面改动撤销，因为真实落键数量不确定）后，再设 `task.gate.typed_line = ""`、`task.gate.typed_overflow = False`、`b._focus = None`（行内容未知则 fail closed 置空 + 未知焦点 floor，避免残留半截行缓存让后续 Return 误判）；`task.gate.typed_in_task` **保留 True 不改回 False**（保守使后续 `cmd+w` 再问一次）。
           - 对 `uncertain`：`task.gate.typed_line = ""`、`task.gate.typed_overflow = False`、`b._focus = None`（`held` 同样保守恢复为 `held_before` 并以客户端已释放为准——客户端在 `uncertain` 时已被要求杀掉 helper 或关闭 lease，外层仍发一次兜底释放），发送账本已由 `_may_have_sent`/`NO_ACKNOWLEDGEMENT` 路径保守计入 `_sent`。
           - 触发一次受控兜底释放（发 `computer.input.cancel(cancel_scope="cmd", cmd_ids=[view_session.cmd_id], min_valid_epoch=0)` 或 lease 关闭触发客户端释放其持有的全部键鼠，不需要拿任务资源锁等待）。立即结束本微批，剩余队列全标 `not executed due to partial/uncertain prior step` 并取消对应 `assessment`，把精确回执（含 `typed_chars`、原始错误详情）写入 `commit_log` 供模型下轮“先看新屏幕/UIA 再决定，绝不盲重复”。
  4. **流式等待衔接**：当模型响应流尚未结束而队列暂时空了：消费者用 `asyncio.wait` 同时等 `queue.get()` 任务与 `task.cancel_event.wait()` / `b.interrupted.wait()`（任一取消信号先就绪则立即取消 `queue.get()` 任务并退出循环排空标记，**绝不裸 `await queue.get()` 导致取消后永远挂起**）。生产者流结束时向队列放入哨兵 `None`，消费者收到 `None` 后若队列已无其他项则正常结束微批；若模型流被本地改口主动取消（`response.aclose()`）或提前结束，未产出的部分本就不存在，已执行回执已全部写入 `task.commit_log`，下一轮自包含规划请求会自动携带最近 8 条真实回执摘要汇报给模型（见 §10.5）。

### 8.4 资源锁键、路由矩阵与客户端准入矩阵

#### 步骤路由矩阵（由 `route.py` 确定性决定，模型不直接输出 `channel`）

模型 `act` 11 种 `do` 中，10 种动作型 `do` 按下述映射经 `parse_line(..., width=basis.width, height=basis.height, elements=basis_table)` 转为 Freefall `Command`（内部 verb），`pause` 转为本地 `LocalPause` 不查本表：

- `press_element(n)` → `press #{n}` → `verb="el_press"`（`args` 含 `el=n, element=<el dict>, table=table_id`）；`type_element(n, text)` → `type #{n} "..."`（先分片）→ `verb="el_type"`；`click` → `click x y` → `click`；`double_click` → `double x y` → `double`；`right_click` → `click x y right` → `verb="click", args["button"]="right"`；`scroll` → `scroll x y 0 dy` → `scroll`；`drag` → `drag x1 y1 x2 y2` → `drag`；`type_text` → `type "..."`（先分片）→ `type`；`hotkey` → `press <keys>` → `press`；`open` → `open "..."` → `open`（进入 `_dispatch` 前由 `as_sent` 规范化链接）。

随后 `route.py` 对元素命令**先取 `el = basis_table.elements.get(n)`**（`None` 或 `el.get("enabled") is False` 直接拒路由，绝不只凭 `fl_meta`）查下表：

| 模型 `do` / 转换后 `parse_line` 内部 verb | 条件（权限上限来自客户端 `mode_ceiling` 与元素 `fl_meta`） | 选定 `channel` | `WireFastCommand.mode` | 获取的 `ResourceKey` |
|---|---|---|---|---|
| `press_element` / `el_press`（`press #n`） | 元素 `role` 不在 `field/combobox/document`（非文本输入框）且 `fl_meta.el_act[n]` 含 `"invoke"`/`"toggle"`/`"select"`/`"expand"` 任一（客户端执行时按 `uia.rs` 顺序选一个 pattern，不做多模式串联） | `uia`（`ax_only=True`） | `background`（dry-run 时 `dry-run`） | `{("proc", target_id, pid, pid_start)}`（`pid` 取自 `el_proc[n]`，`pid_start` 取自 `procs[str(pid)]`） |
| `press_element` / `el_press`（`press #n`） | 同上，但元素 `el_act` 只有 `"default_action"`（Legacy 默认动作）且无前四种现代 pattern | `uia`（`ax_only=True`，客户端 `plan_act` 在 Invoke/Toggle/Select/Expand 都不可用且非字段类时才走 `UiaAct::DefaultAction`，与 `uia.rs:487` 一致） | `background`（dry-run 时 `dry-run`） | `{("proc", target_id, pid, pid_start)}` |
| 同上 `press_element` | 元素是字段类（`field/combobox/document`）或非密码可交互但无上述后台 pattern，且用户 `mode_ceiling == "drive"`（允许前台） | `foreground`（客户端对该元素中心点击以聚焦/按压；非密码字段） | `drive` | `{("fg", target_id)}` |
| 同上 `press_element` | 用户权限上限不允许前台（`background`/`dry-run`），且无后台 pattern | **不产生下发命令**：直接在候选评估阶段返回 `route_rejected` 原因（写入 receipt 反馈给模型，不进入客户端），让模型改用可后台操作的元素或询问用户 | — | — |
| `press_element` 命中密码（`role="password"`） | 任何权限 | 密码框聚焦属于敏感准备：若 `mode_ceiling=="drive"` 走 `foreground` 点击密码框聚焦（允许点聚焦，允许后续用户手输；不带任何密码文本），否则拒路由 | `drive` 或拒路由 | 同上 |
| `type_element` / `el_type`（`type #n "..."`） | 元素 `role != "password"` 且 `el_act[n]` 含 `"set_value"` | `uia`（`ax_only=True`，严格按上游 `uia.rs::plan_act` 语义 `SetValue(current + text)` **追加**文本，不改语义为覆盖；提示词明确告知 `type_element` 是追加文本） | `background` | `{("proc", target_id, pid, pid_start)}` |
| 同上 `type_element` | 元素不支持 `set_value` 且非密码，且 `mode_ceiling=="drive"` | `foreground`（客户端先确认该元素聚焦，再用快速 SendInput 输入；若需先点击聚焦由客户端在 lease 内原子完成“点元素中心→确认焦点→打字”） | `drive` | `{("fg", target_id)}` |
| 任意打字命令（`type_element` 或 `type_text`）命中密码 | 任何权限，**包括 `confirmed=true`** | **不路由到客户端执行打字**（V1 硬政策 E10）：在进入 `_dispatch` 前直接生成 `password_manual_only` 结果与提示（或若走客户端预检也被客户端 `password_manual_only` 拒回，双保险） | — | — |
| `type_text`（`type "..."`，无元素参数） | 无显式 `#n` 元素；永远绑定到全局焦点 | **绝不走 `uia` 后台通道**（避免无 `SetValue` 目标乱写）；走 `foreground`（`mode_ceiling` 允许 `drive` 时），客户端在 lease 内验证当前焦点窗口/控件非密码且符合预期再打字；若权限上限不允许前台 → 拒路由反馈模型改用 `type_element` | `drive` 或拒路由 | `{("fg", target_id)}` |
| `click` / `double_click` / `right_click`（`click`/`double`）、`move`（`move`）、`scroll`、`drag`、`hotkey`（`press` 无 `#`） | `mode_ceiling == "drive"` | `foreground`（严格坐标/键鼠通道，模型明确写 `click` 就不偷偷换成别的元素 Invoke，避免误按重叠元素） | `drive` | `{("fg", target_id)}` |
| `focus #N`（`el_focus`，仅 HTTP 白名单可产出） | `mode_ceiling == "drive"` 且 `role != "password"` | `foreground`（客户端在 lease 内用 UIA `Focus()` 或点击元素中心聚焦；注意上游 `uia.rs:460-467` 规定后台模式一律拒绝 `Focus`，故后台绝不路由 `el_focus`） | `drive` | `{("fg", target_id)}` |
| 同上 `focus #N`（`el_focus`）但目标为密码框 | `mode_ceiling == "drive"` | `foreground`（仅聚焦准备用户手输，不附带任何文本，同密码 `press_element` 聚焦策略） | `drive` | `{("fg", target_id)}` |
| 同上裸像素/全局键鼠 | `mode_ceiling` 为 `background`（不允许前台） | 优先尝试 `window_msg` **仅限安全受限场景**：仅当该点命中的窗口属于已声明目标进程（`pid`/`pid_start` 明确）且非密码、非浏览器/WebView2 跨进程焦点场景，且命令是无修饰单键（非 `hotkey` 组合、非 `drag`、非 `move`、非 `type_text` 盲打；仅 `click`/`double`/`scroll` 坐标动作或单键 `press`）时，允许映射 `window_msg`（点击/滚轮/单键消息）；其余拒路由反馈模型改用 `press_element`/`type_element` | `background`（映射 `window_msg` 时）或拒路由 | `{("proc", target_id, pid, pid_start)}`（**与 `uia` 共用同一进程锁，绝不另起不相交的锁**） |
| `open` | `mode_ceiling == "drive"` | `foreground`（客户端在 lease 内调用 `ShellExecuteExW` 打开应用/文件夹/URL：**不移动系统光标、不发键盘**，但因可能改变前台焦点窗口，需要持 `fg` 锁） | `drive` | `{("fg", target_id)}` |
| `open` | `mode_ceiling` 为 `background` | **拒路由**（后台启动新 GUI 应用通常会抢用户前台焦点），反馈模型用 UIA 操作已打开的目标应用或请用户打开/授权 | — | — |

补充不变量：
- `window_msg` 和 `uia` **共用同一个 `("proc", target_id, pid, pid_start)` 锁**，因此同一进程绝不会出现 UIA pattern 与窗口消息同时写 UI 线程/undo 栈的情况；不同 `pid` 的后台任务之间才真正并发。
- 路由阶段拒路由的步骤不调用客户端（记为 `not_dispatched` 原因 `route_blocked` 并反馈进模型回执，但同样计入“本步未执行，跳过本微批后续依赖步骤”防止模型后面接一句回车误提交）。
- `pid_start` 由客户端通过 `GetProcessTimes` 读取的 64 位 `FILETIME` 整数提供；锁键和 `WireFastCommand.pid_start` 用十进制 uint64 整数；客户端 UIA worker 在执行前再次校验目标元素实际 `ProcessId` 和进程创建时间与命令 `pid`/`pid_start` 完全一致（不一致拒 `stale_target`，防 PID 复用）。

#### 客户端本地权限准入矩阵（`winlive` `safety_local.rs` 强制执行）

客户端持久保存**本地用户设置**的权限上限 `mode_ceiling`（`session.create.mode` 初始值反映用户本地设置，大脑不能在真实运行中通过普通任务把上限抬高；用户本地切换上限时客户端发 `client.state` 同步并立即撤销超出新上限的活动 lease）：

| 本地 `mode_ceiling` | 允许的 `WireFastCommand` | 客户端行为 |
|---|---|---|
| `"dry-run"` | 所有 `mode="dry-run"` 的合法解析命令 | 只计算计划 OS 事件与目标并返回 `outcome="executed"`, `observed.via="dry-run"`, `verified="unknown"`，**不调用任何 SendInput/SetValue/PostMessage/ShellExecute** |
| `"guide"` | 不接收输入 `computer.commands`（draw 走 `ink.draw`）；任何 `computer.commands` 非 dry-run 一律拒 | 客户端代码层硬拒输入，不依赖大脑 |
| `"background"` | `channel` 为 `"uia"`（`ax_only=true`）或受限 `"window_msg"`，`mode` 为 `"background"`（或 `"dry-run"`） | 拒绝一切 `channel="foreground"`（报 `background_mode`）。后台 `uia` 绝不把窗口 `SetFocus` 拉到前台（沿用 `uia.rs` `background_focus` 检查：`wants_focus` 会抢前台的 pattern 直接拒） |
| `"drive"` | 允许 `"foreground"`（`mode="drive"`）、`"uia"`、`"window_msg"`、`"dry-run"` | `foreground` 必须持有效 `lease_id`；`uia` 仍优先不动鼠标，只有路由显式给 `foreground` 才动前台 |

`WireFastCommand.mode` 与 `channel` 的匹配必须严格满足：`channel=="foreground"` ⇒ `mode in ("drive","dry-run")`；`channel in ("uia","window_msg")` ⇒ `mode in ("background","dry-run")`；不匹配直接拒 `bad_command`。

补充一条跨模式恒成立的安全不变量：**`protected_uia_windows`（确认卡原生窗口及宿主 PID 对应的确认窗口）在任何模式下都不是自动化目标**——`ax.elements` 采集时排除其 UIA 子树；`uia`/`window_msg`/元素命令解析后若目标属于该集合，一律返回 `not_dispatched`（`protected_window`），`confirmed=true` 也不例外（详见 §9.3）。

### 8.5 时间常数统一闭合表（消除 lease / 超时 / 锁冲突）

所有数字在全文档统一，禁止别处出现另一套值：

1. **前台单步（`channel="foreground"`，`channel` 内串行）**：
   - 大脑在 `_finalize`（含确认）完成并拿到 `allow` 后进入 `FastWireSink.execute`，在 `execute` 内处理“用户暂时手忙”的重试（**此重试循环每次不拿锁或瞬时拿锁释放**）：
     - 总尝试窗口 `BUSY_RETRY_WINDOW = 800ms`：每次申请资源锁（`lock_timeout=0.3s`）→ 发 `fl.lease.request`（客户端立即检查鼠标静止 ≥60ms、键盘 ≥200ms 无输入、无 `user_held` 键按住、无 `il_blocked`、无活跃 lease；**满足才签发，不满足 ≤10ms 回 `granted:false`**）。
     - 若 `granted:false`：立即释放资源锁（不占锁 sleep），在 `epoch`/`revision` 未变且未取消前提下 `await asyncio.sleep(0.1)`（锁外退避）后重试，直到 800ms 窗口耗尽；耗尽返回 `outcome="not_dispatched", error="mouse_busy: user remained active"`（客户端未注入任何事件）。这保证**用户正在打字时前台任务只是排队等待空隙，既不抢焦点也不把自己变成持久 `paused`**。
   - 一旦 `granted:true`：客户端给出 `hard_deadline_t = grant_t + (timeout_ms + 200ms)`。大脑下发的该 `WireFastCommand.timeout_ms` 按类型计算：
     - `click/double/right_click/scroll/open`：默认 **`timeout_ms = 500`**（对应 lease TTL = 700ms；`open` 的 `ShellExecuteExW` 调用本身 <30ms 立即返回，后续窗口启动等待在锁外 settle/waiting_screen 做，**绝不在锁内等应用启动 2 秒**！）。
     - `hotkey` / `press` 键：默认 `timeout_ms = 400`（TTL 600ms）。
     - `type` / `type_text`（已按统一上限 `MAX_TYPE_CHUNK=100` 预分片）：设当前分片字符数 `n`（1..100），客户端每次 `SendInput` 发送一个字符的 UTF-16 单元（sayhand 逐字调用方式，减少一次大批 records 在记事本丢字的风险），打字间隔 `gap_ms = min(preferred_gap_ms, max(2.0, 650.0 / n))`（`preferred_gap_ms`：fast 2.5ms / balanced 3.5ms；即便客户端检测到前台焦点短暂不稳主动放慢到 5ms/字，100 字也仅 500ms）：`type` 步统一 `timeout_ms = 1000`（对应 lease TTL = 1200ms），客户端在超时前留至少 120ms 完成释放按键与归还光标。客户端随后对新焦点控件做轻量交付核验（非密码普通输入控件 UIA 读回或在 `observed` 报字符计数变化状态）用于 `verified` 字段。
     - 客户端还强制 `command_effective_deadline = min(received_t + timeout_ms/1000, lease.hard_deadline_t - 0.12)`；到达 `effective_deadline` 立刻停止注入下一个字符/事件并执行释放与归还。
   - 客户端在该单命令完成后**立即发送 `FastCommandResult`**（`release_confirmed=true`），随后完成光标/按键清理并**立即自动发送 `fl.lease.closed`**（无需大脑先发 `fl.lease.close`；若大脑在回执前发 `fl.lease.close` 则走提前中止路径，同样最终只发一次 `fl.lease.closed`）。
   - **大脑释放 `("fg", target_id)` 锁的条件**：收到该命令 `FastCommandResult`（`release_confirmed=true`）**并且**收到 `fl.lease.closed`（二者都在单任务消费者内顺序收集）。若超过 `timeout_ms + 600ms`（大脑本地时钟余量）仍未收齐，大脑发送 `fl.lease.close`；再超过 500ms 仍未收齐 → **大脑主动关闭该客户端 FastSession WebSocket**（断连触发客户端本地断线看门狗立即释放全部按键并停止 lease），锁随连接断开安全释放并把 target 标记离线。绝不存在“大脑超时放锁但客户端还在打字”的窗口。
   - 前台 `ResourceKey` 锁与 lease 释放之后，才在**锁外**做 §8.3 的屏幕 settle 和模型回执打包。

2. **后台 `uia` 步（`channel="uia"`）**：
   - `timeout_ms` 默认 **`1000`**（范围 100–1500）。客户端 UIA helper IPC 预算 = `timeout_ms - 120ms`（即 ≤880ms），外加 120ms 中止/清理窗口：
     - helper 在调用 pattern 前发 `started`、完成后发 `done`；`ValuePattern.SetValue` 为同步调用，成功后同一 helper 请求内立即读回 `ValuePattern`（非密码）做 `verified` 校验（<30ms），不做 PostMessage 式的 1.3s 慢轮询。
     - 若在 `started` 之前超时或收到 `computer.input.cancel`：该请求尚未执行 pattern，直接标记取消返回 `not_dispatched, release_confirmed=true`。
     - 若已发 `started` 而未在预算内完成：主客户端发送取消标记后最多等 100ms，未完成则**终止该 UIA helper 子进程**（Job Object 强制结束，进程死即停止一切 COM 调用），**等到操作系统确认子进程句柄退出**后返回 `outcome="uncertain"`, `release_confirmed=true`（若随后确认未执行可报 `not_dispatched`，但进程内不确定时一律报 `uncertain` 更安全），然后重启替补 helper worker 供后续任务使用。
   - **大脑释放 `("proc", ...)` 锁条件**：收到该 `cmd_id` 的 `FastCommandResult` 且 `release_confirmed == true`，或者 WebSocket 断开（客户端进程失联，其 Job Object 随客户端退出而 `KILL_ON_JOB_CLOSE` 杀掉所有 UIA helper）。因为 helper 进程已死、不会再发任何 UIA 调用，所以放锁严格安全，绝不按时钟盲放。`window_msg` 步同理（见下）。

3. **后台 `window_msg` 步**：
   - 客户端只用非阻塞 `PostMessage`（不用会卡死在无响应窗口上的裸 `SendMessage`；若用 `SendMessageTimeout` 上限 50ms），把一条命令规划为**最多 30 条窗口消息**的固定小批（点击 down/up、滚轮、单字符 UTF-16），投递循环本身 **<30ms** 完成；对按键归属窗口检查 `WindowFromPoint`/目标进程归属/`background.rs` 规则（不通过直接 `not_dispatched` 报 `off_target_window` 等，0 消息发出）。
   - 投递完立即回 `FastCommandResult(outcome="executed", release_confirmed=true)` 释放进程锁；文字是否真正进框的校验放到**锁外**随后的元素表更新/截图中验证（模型下一步看到结果再决定），不占锁做慢读回。因此 `window_msg` 锁内耗时恒 <50ms，没有任何超时悬挂。

4. **打字分片与 `line` 长度**：
   - `quote()` 只转义 `\`、`"`、换行与制表符（`commands.py:128-131`），中文原样保留。**全通道统一 `MAX_TYPE_CHUNK = 100` 字**（不分多套上限），此时 `type "..."` 行最长 `2*100 + 8 = 208` 字符；`WireFastCommand.line` schema **`maxLength: 512`** 充裕。
   - `act` 结构化工具的 `type_text`/`type_element` 在 `step_loop` 生产者切成 ≤100 字的片段生成多个 `type` / `type #n` `Command`（用上游 `quote` 构造行再 `parse_line(..., elements=basis_table)`——元素片段必须传 `elements`；按 Unicode 字符切且绝不拆开 `\r\n` 对或 UTF-16 代理对；在空格/标点处优先断行）。超长双保险：① 生产者入队前对所有 `type` 与 `el_type` 命令做 `len(cmd.args["text"]) <= 100` 硬断言（上游 `_type_too_long` 只查 `verb == "type"`、不查 `el_type`，见 `loop.py:1341`）；② 万一有漏网 `type` >100 字进入 `_dispatch`，上游 `refuses` → `_type_too_long` 会读 `FastWireSink.backend.max_type_chars`（固定 100，`MAX_TYPE_CHUNK=100`）将其拒绝（不静默截断）。HTTP 行语法则由模型自己把 `type` 行写短（提示词建议每行 ≤80 字），任何 >100 字的 `type`/`type #n` 行直接判 `Rejected` 结束本微批后续盲执行，不代模型悄悄切片。长文在同一微批内连续执行这些分片（每片之间释放资源锁并做 `fast` 短 settle），不需要重新问模型。

5. **settle 位置**：统一在**资源锁和 lease 已释放之后**在 `step_loop` 消费循环里执行（参数：`fast` quiet 40ms/max 200ms；`normal` quiet 90ms/max 450ms；`patient` quiet 150ms/max 1200ms；`none` 0ms），客户端本身收到 `settle_hint` 只用于内部极短的焦点确认（≤50ms），不承担长 settle。

### 8.6 代次（epoch/revision）、幂等 `op_id` 与客户端状态收敛

1. **代次事实源与比较规则**：
   - Python `TaskContext` 维护 `epoch`（初始 1）与 `revision`（初始 1）。只有 Python 增减它们。
   - `WireFastCommand` 携带 `epoch` 与 `revision`；`computer.input.cancel` 显式携带 `min_valid_epoch` 与 `min_valid_revision`。
   - Rust 客户端为每个 `task_id` 保存 `TaskGateState { max_epoch: u64, max_revision: u64, cancelled: bool }`（存于 `HashMap`，上限 2048 个任务条目，满时淘汰最早已终态且非活动任务；活动任务永不淘汰）：
     - 收到 `computer.input.cancel`：若 `task_id` 存在，执行 `s.max_epoch = s.max_epoch.max(msg.min_valid_epoch)`、`s.max_revision = s.max_revision.max(msg.min_valid_revision)`（`cmd` 范围取消时只把列出的 `cmd_ids` 标记 `cancelled_cmd` 集合，不改整任务 max，除非显式传 `min_valid_epoch>0`），立即作废该任务/这些命令尚未注入的队列、中止当前打字循环、撤销对应确认卡。
     - 收到 `computer.commands`：
       - 若 `task_id` 不在表中 → 插入 `{max_epoch: cmd.epoch, max_revision: cmd.revision, cancelled:false}`（**因此 Esc Esc 或别的任务停止后，新建的 `task_id` 完全不受旧状态影响**）。
       - 若 `cmd.epoch < s.max_epoch` 或 `cmd.revision < s.max_revision` 或 `s.cancelled` → 拒 `not_dispatched`（`stale_epoch` 或 `stale_revision`）。
       - 若 `cmd.epoch > s.max_epoch` 或 `cmd.revision > s.max_revision`（更新代次命令先于/替代 cancel 到达——同一条 WS 有序不会乱序，跨重连或重发时可能出现）→ 先本地执行与新代次冲突的旧动作中止，再把 `s.max_epoch = max(s.max_epoch, cmd.epoch)`、`s.max_revision = max(s.max_revision, cmd.revision)` 收敛到命令携带的新代次后执行。与 cancel 配合满足：**任意两条消息不论重复多少次、以何种顺序组合，最终客户端 floor 恒等于所见过 `(epoch, revision)` 的最大值**（`max` 半格幂等交换律），永远不会因重复 cancel 多加了 epoch 而把合法新命令卡死。
     - `min_valid_epoch` 的传递：Python 每次执行 `task.epoch += 1` 时，把当前 `task.epoch` 作为 `min_valid_epoch` 放进 `computer.input.cancel` 发给客户端；客户端 `max_epoch` 变成新值后，任何 `cmd.epoch <= old_epoch` 的旧包全被拒，而 `cmd.epoch == 新 task.epoch` 的新命令被接受（因为比较用 `<` 而非 `<=`！**规则精确为 `cmd.epoch < s.max_epoch` 拒绝、`cmd.epoch >= s.max_epoch` 且 `>= s.max_revision` 接受**——`max_epoch` 语义是“最低合法 epoch”）。检查一致性：cancel 带新 `task.epoch`（例如从 1 变 2，传 `min_valid_epoch=2`）→ 客户端 `max_epoch` 变为 2 → 旧 `epoch=1` 拒绝（`1 < 2`），新 `epoch=2` 接受（`2 >= 2`）——完全闭合！初始新 task `epoch=1`，客户端无记录时插入 `max_epoch = cmd.epoch` 也接受 `cmd.epoch == max_epoch`。字段名统一固定为协议表中的 `min_valid_epoch` 与 `min_valid_revision`，语义即“最低合法值（含边界）”，比较运算严格按 `<` 拒绝、按 `>=` 接受执行。

2. **Rust 本地中断标志（纯本地瞬时门，不代表线上新 epoch）**：
   - Rust 钩子线程绝不修改 `task.epoch`（钩子线程也拿不到 Python 的值）。它只递增一个**纯本地的 `local_abort_seq: AtomicU64`**（内部整数）供本地执行线程检测：
     - 前台执行器在每次 `SendInput` 前读取该任务当前记录的 `local_abort_seq` 快照，若发现已变则停止本次注入并回 `not_dispatched` 或 `partial`；
     - 同时把本地 `foreground_frozen = true` 置位，在收到大脑对本次事件处理后的新 `fl.lease.request`（其中带有大脑已递增后的新 `epoch`/`revision`，且满足 `cmd_epoch >= task_floor`）或明确恢复信号前，**不再签发新的前台 lease**；
     - 随后客户端发送 `computer.input.nack(scope="user-input", namespace="foreground", user_input_seq=当前最新用户输入序号, ...)` 给大脑，由**大脑走唯一的状态变更入口**决定是否把任务转 `paused` 并递增 Python `epoch`、发 `computer.input.cancel(min_valid_epoch=新epoch)`（带回的新 cancel 与 `fl.lease.request` 通过新 epoch 自然解除本地 `foreground_frozen`——规则：客户端收到 `fl.lease.request` 时若其 `epoch >= 当前客户端记录的 min_valid_epoch` 且 `revision >= min_valid_revision`，解除本地 freeze 检查并正常处理 lease 申请）。

3. **用户 `nack` 的大脑分级处理与幂等**：
   - `scope == "escape"`（双击 Esc，1 秒内两次）：
     - **客户端本地立即动作（不等大脑回复）**：停止一切通道新的输入派发、中止正在进行的打字/拖拽、释放全部 Agent 按键与鼠标键；**终止全部 UIA helper 子进程**（Job Object 强制结束，瞬间中止任何在途阻塞 UIA 调用，客户端队列中未发给 helper 的请求全部取消并逐条回 `not_dispatched`），对所有在途前台 lease 关闭并发 `fl.lease.closed`；关闭所有本地确认卡窗口并向大脑回对应 `confirm.reply(approved=false)`；撤回全部屏幕预览圈。随后发送 `nack(scope="escape", ...)`（沿用 §7.5 已列字段，不新增字段）。
     - **Esc 后客户端代次与新老任务隔离规则（只用已有 `task_id` 与 `min_valid_epoch`）**：客户端维护集合 `awaiting_esc_cancel: set[task_id]`。触发 Esc 时把当前 `task_state` 中所有已知 `task_id` 加入该集合；此外，Esc 后 **150ms** 内才首次出现的未知 `task_id`（覆盖大脑在收到 Esc 前几毫秒刚创建、首条命令还在传输途中的老任务）也加入该集合（若某未知任务只是恰好在这 150ms 窗口内创建的全新任务，加入后若 1.0s 内没收到大脑对它的 `computer.input.cancel`，自动从 `awaiting_esc_cancel` 移除恢复正常，不会永久卡住）。
       - 对 `task_id` 在 `awaiting_esc_cancel` 中的任何 `computer.commands`：一律拒绝并立即回 `not_dispatched`（`error="escape_stopped"`，`release_confirmed=true`）。
       - 收到该任务的 `computer.input.cancel` 时：把它从 `awaiting_esc_cancel` 移除，同时按既有 `max` 规则把 `min_valid_epoch` 合入 `max_epoch`（大脑传来的是已递增的新 epoch）。此后**旧 epoch 的迟到命令因 `cmd.epoch < max_epoch` 继续被拒**，而显式恢复后的新命令携带新 epoch 可以执行。不在 `awaiting_esc_cancel` 中的全新 `task_id`（Esc 150ms 窗口后创建，或窗口内自动解封的新任务）按正常规则立即注册执行。
     - **大脑收到 `scope="escape"`**：遍历 `target_ctx.tasks` 中**所有非终态任务（`state` 不属于 `done`/`cancelled`）**——包括 `queued`/`planning`/`executing`/`waiting_*` 以及已经处于 `paused` 的任务——取消它们的微批循环、递增各自 `task.epoch += 1`、向客户端逐一发送 `computer.input.cancel(cancel_scope="task", task_id=..., min_valid_epoch=新epoch, min_valid_revision=task.revision)`，统一置为 `state="paused", pause_kind="escape", resumable=True`（已经 paused 的保持 paused 但代次同样抬升以拦住旧在途包）；调用 `ConfirmBroker` 撤回本 target 所有未答确认；对活跃 lease 发 `fl.lease.close`；本地常开语音监听挂起（`asr_local` 暂停把新语音送入任务，用户需显式重新开启语音或按 PTT/打字下达恢复）。
   - `scope == "user-input"`：
     - 大脑按 `(target_id, user_input_seq)` 去重：若 `user_input_seq <= target_ctx.last_handled_takeover_seq`，忽略这次重复通知（**同一次物理点击/同一次用户按键爆发产生的多个 nack 不会导致多次 epoch 递增**）；否则记录 `last_handled_takeover_seq = user_input_seq`。
     - 按 `namespace` 处理：
       - `"foreground"`（默认）：只处理当时持有前台 lease 或正在派发 foreground 命令的任务——对这些任务调用 `pause_task(task, pause_kind="user_takeover", resumable=True)`（`epoch += 1`、发 `computer.input.cancel(min_valid_epoch=新epoch)`、关闭其未完成确认、关闭其 lease 并发 `fl.lease.close`、释放按键）；**没有持有前台 lease 的后台 UIA/`window_msg` 任务以及仅在排队的其他前台任务不受影响**（前台排队任务继续按用户静止窗口正常调度，见下）。
       - `"uia"`：只暂停在该目标 `pid` 上有正在执行 UIA 命令的任务（按 `cmd_ids` 找到任务）。
       - `"all"`：暂停所有活动任务。
   - `scope == "permission"`：客户端权限被系统撤销/钩子失效/屏幕遮罩失效等导致无法保证安全监听时触发——暂停本 target 所有正在执行的任务（`pause_kind="user_takeover"` 或专用提示，`resumable=False` 需修复权限后重开），并释放全部按键。

4. **接管后的恢复规则（消除“自动恢复 vs 持久暂停”矛盾）**：
   - **抢占前未借用成功（`user_active`/`mouse_busy`）**：不算接管，任务状态保持 `executing`（HUD 子提示“等待你的手停一下”），由 sink 内最多 800ms 的锁外退避循环自动重试；若 800ms 后仍忙则结束当前微批并在 `TaskContext` 设置 `retry_backoff_until`（等下一次 `last_user_input_t` 后静止 250ms 再唤醒规划），**任务从不进入 `paused`**，用户手一停它会自动继续。
   - **正在执行中被用户物理键鼠真正打断（`nack user-input` 或本地 hard stop 对应活动 lease）**：**只有持有当时前台 lease 的任务**进入 `paused(pause_kind="user_takeover", resumable=True)`，**不自动恢复**（防止用户手一停 AI 又插进来），必须等：
     - 用户点 HUD 上该任务的恢复按钮（`fl.task.control op="resume"`，本地可信点击 UI 触发），或
     - 用户说出严格匹配的恢复短句（见 §10.2 `resume` 规则），或
     - 用户直接下达针对它的新指令/修订（`submit_user_input` 合并进该任务并 `revision+1, epoch+1` 后自动继续）。
   - 其他未在执行的排队前台任务不受这个 `paused` 影响，可继续按前台公平队列拿到资源执行（用户正在操作时它们仅按 `user_active` 短暂退避）。

5. **幂等 `op_id` 规则**：
   - `op_id = "op_" + sha256(f"{task_id}:{step_serial}:{canonical_line}:{channel}:{view_key}").hexdigest()[:24]`（总长 27 字符 ≤64）。其中 `step_serial` 取自 **`TaskContext.step_seq_counter`**（从 1 开始，每生产一个具体待执行的 `Command` 步骤实例就 `+= 1` 分配一次，任务终身单调递增、从不复用）。
     - **分配时机**：在 `step_loop` 生产者每生成一个要入队的 `Command`（含分片产生的子片）时，一次性生成该 `StepItem` 的 `cmd_id` 与 `op_id`（`cmd_id` 仍由 `FastSession.next_cmd_id()` 分配，同一 `StepItem` 固定不变）；之后传输层对**同一个 `StepItem`** 的任何重发/重投都原样复用这组 `op_id`/`cmd_id`。
     - **为什么不把 `revision`/`step_idx` 单独放进 `op_id`**：用户在屏幕已变化后完全可能故意让模型在同一任务里再点一次同一个按钮——新的规划步骤会拿到新的 `step_serial`，因此获得新 `op_id`，不会被客户端幂等缓存误判成“重复投递”而漏点；而上游 `Brain` 的 `_repeats`/`_same_line_stuck` 重复循环守卫仍然保留，负责拦住失控的死循环连点。
     - 客户端维护 `completed_ops: dict[str, FastCommandResult]` LRU（容量 4096 条）：收到命令先查 `op_id`，命中直接返回缓存的首次 `FastCommandResult`（改发当前连接包络、`at` 保留原执行时刻并设 `outcome="already_satisfied"`，**绝不再次调用 SendInput/SetValue**）。对于 `in-flight` 尚未完成的相同 `op_id` 并发到达：客户端将第二个请求挂到同一个进行中的 promise 上等待同一结果，绝不并发执行两次。

### 8.7 公平性、优先级与饥饿防护

- 锁内只做单条命令的实际下发与终态回执等待（典型 20–150ms，上限受上述硬死线约束），所以任何前台任务最多等前一个前台步的一个短命令时间即可拿到锁。
- 前台公平队列：相同优先级按 FIFO；单个任务连续执行 2 个前台步骤且另一个不同任务的前台请求已等待 ≥300ms 时，调度器在下一个步骤前让等待最久的不同任务先执行（**跨步公平**，步内原子动作不拆断——例如“点输入框→打字”若作为路由合并的单个原子 step，在客户端一次 lease 内完成；模型分开发的两步之间允许被插队，但客户端 `keys_elsewhere`/前台焦点复核会在下一步打字前检查焦点是否还在预期窗口，不在则拒 `stale_target` 绝不打进别人的窗口！）。
- 释放按键、急停、`computer.input.cancel`、`fl.lease.close` 拥有最高优先级：客户端协议读循环与本地执行器控制通道分离，收到控制帧立即处理，不排在正在等待的长 `settle` 后面（客户端把 settle 放在主 loop 外且用 5ms 分片可中断循环）。

---

## 9. 安全架构、可信确认与隐私

### 9.1 四层防线（完整继承上游 `SafetyGate` 与 `Brain`）

1. **第一层：上游 `Brain._plan` + `FastGate`（继承 `WireGate` → `SafetyGate`）**
   - 持久 `FastGate` 每任务 1 个，初始化参数与上游 `WireGate` 完全对齐：`threshold=cfg.risk_threshold`、`timeout_s=cfg.risk_timeout_s`、`mode=cfg.risk_check if not live else "mutating"`、`confirmations=getattr(session,"confirmations",True)`、`platform="windows"`、`fast_path=cfg.risk_fast_path`，`live = task.dry_run == False`；上游 `SafetyGate` 的 `rule_check`、`system_check`、`permission_check`、`always_ask`（凭据/签名/支付 `force=True` 永远问）、`floor`（目标名字 Send/Submit/Delete/Pay、Return 在聊天框、空垃圾箱、盲目标 `blind`/`unread` 强制问、Tab 逃逸等）和 `line_check`（整行累计输入回车前检查）原封不动生效。
   - `held` 合并：`WireGate.reported_held` 读 `s.state["held"]`（客户端发规范化全量按键列表）；`sync_held` 在步开始前由我们同步 `FastWireSink.held`（基类 `Brain._dispatch` 本身不做 `SessionBrain` 的 `sync_held` 调用——检查基类：`sync_held` 在 `SessionBrain._dispatch` 第 910 行！因此我们 `FastTaskBrain` 在调用 `_dispatch` 前显式执行 `sync_held(self.executor.held, view_session.state.get("held", []))` 并同步 gate.held 用户键，见下）。**明确这一步不可漏**：在 `step_loop` 每次 `_dispatch` 前执行 `sync_held(view_session.gate.held, current_reported_held_list)`（把客户端报告的 `held` 合入 gate.held 并记录快照供回滚），保证上游 `held_keys()` 同时包含用户按住键与 Agent 计划 held 键。
   - `pid`/窗口身份与终端规则：`type` + Return 到控制台/Windows Terminal 时走 `safety/terminal.py` 与 shell deny 规则。目标管理员 IL 更高时客户端硬拒。

2. **第二层：重叠 Decider 风险预评估与防二次发送**
   - `assess` 任务在流式产生 `Command` 并经 `_plan` 同步后立即 `create_task` 并发执行（最多本微批 ≤16 个预评估在飞，随微批上限天然有界）；消费侧严格按命令顺序 `await assessment` 后进 `_finalize`。Decider 失败/超时按上游规则转 `confirm`（fail closed）。
   - `first_press` 预取：只对**已经确定将发给某命令的 `_plan` 结果**算 `assess`（我们本身就是流式一闭合就 `assess`，无需再另外猜模型还没写的行；不执行预猜命令）。对于 `quick` 纯文本道：`quick` 只允许 `open`（白名单/明确 URL/应用名）和 `reply`/`done`，且 `open` 同样过 `SafetyGate`。
   - `_resend_verdict`（上游内置）：同一任务跨轮通过 `carry_sends` 保留 `_sent`，同一消息同一接收方已发过一次再次发送时 `force=True` 强制确认，防模型重复发消息（上游 issue #95）。

3. **第三层：客户端动作前最后检查（本地 <2ms）**
   - 本地权限上限 `mode_ceiling` 与 `channel`/`mode` 准入矩阵、密码拒打 `password_manual_only`（即便 `confirmed=true` 也拒）、`lease_id` 有效且未过 `hard_deadline_t`、`epoch`/`revision` floor 与幂等 `op_id` 检查。
   - **坐标来源与帧映射**：客户端用 Freefall Rust `freefall_client_core::lines`（`clients/core/src/lines.rs` 行解析器，与 Python `parse_line` parity 测试保证一致）解析 `WireFastCommand.line` 得到动作参数与坐标；按 `frame_seq` 找到本地缓存的 basis 帧几何元数据（`origin`、`scale`、`frame` 尺寸、`topology_rev`）把 JPEG 像素坐标映射到虚拟桌面物理像素。**忽略 `target` 字段覆盖 `line` 坐标**（`target` 只用于预览和日志交叉校验）。
   - 客户端保留 basis 几何与 ROI 像素窗口：每个 `view_key` 保留最近 **6 个 basis 帧的元数据**及对应 BGRA 图像缓存（内存预算上限 **128 MB/进程**，LRU 淘汰；只保留最近 2 帧全尺寸 BGRA，更老的 basis 帧如果还需要做 ROI 比对则只缓存**以目标点为中心、最大边 256×256 的局部 ROI 像素块**随 basis 记录存储——即在收到带坐标命令规划帧时按当时可能目标点预存 ROI 块，存不下则允许只查最新帧）。若收到命令的 `frame_seq` 对应的 basis 元数据已不在缓存或 `topology_rev` 与当前最新显示拓扑不一致：**拒 `not_dispatched`（`stale_target`）**，不做猜测执行。
   - 区域漂移检查：用当前本地刚抓最新帧（采集时间距现在 <150ms）与 basis 帧在映射后目标点周围 **±(24, 18)** 桌面物理像素框比较（映射到两图各自像素网格），若两帧间有效像素中**超过 15% 的像素任一颜色通道变化 >24**（sayhand `REGION_CHANGED=0.15`、阈值 24），且命令未声明允许漂移（V1 没有给模型开放 `insist` 参数），返回 `not_dispatched`（`stale_target`）。对纯 `uia` `ax_only` 元素命令跳过像素漂移改做 UIA 身份重读（见下）。
   - 元素重读：对 `element` 命令，客户端从本地保存的该 `table` ID 的原始 UIA 节点信息（保留最近 8 张表的 `RuntimeId`/缓存 COM 句柄映射、role、name 与 rect）取出对应元素，通过 UIA helper 重新读取其当前状态：核对 `ProcessId`/`pid_start`、role、名称、`IsPassword` 未变、未禁用（`IsEnabled`），优先使用原缓存 pattern 执行（`ax_only` 要求 pattern 可用，不可用报 `element_no_press` 不点像素）；若元素已从树消失或 rect 大幅移动到屏幕外，返回 `not_dispatched`（`stale_target`）。

4. **第四层：可信本地确认（详见 §9.3）与隐私硬熔断**
   - `frames_held` 触发时：客户端停止外发新画面、本地拒绝一切非释放输入；大脑挂起所有新规划与动作，必须收到 `hold_generation` 已推进且 `captured` 时间晚于恢复时刻的新配对帧才解除。

### 9.2 `ax_focus`、密码与敏感字段底线

- 密码角色统一 `"password"`（上游 `privacy::SECURE_ROLE` 常量）。`AxNode.secure=true` 时由 `privacy::element_table` 自动输出 `role:"password"`、只有矩形坐标（无名称、无 value、无 dialog），且跳过其子树；`ax_focus` 若当前焦点是密码控件则客户端只报 `{"role":"password","title":"","after_cmd":...}`（不报密码内容，也不报可能泄露账号的 title）。
- 打字与密码：凡客户端检测到目标控件 `IsPassword` 或 Win32 `ES_PASSWORD` 样式或 `role=="password"` 的输入字符命令（含 `type`、`type #n`、`WM_CHAR` 消息），**一律返回 `not_dispatched, error="password_manual_only: password fields are typed by the user only"`**（即使 `confirmed=true` 也拒绝）。Space/Return 等提交按键在密码焦点下由上游 `SafetyGate` 的密码 floor 强制弹确认，经用户确认后才可代按（用户自己输入密码后让 AI 帮按登录）。

### 9.3 可信确认协议（本机与远程 VM 统一，`ConfirmBroker` 实现）

目标：模型无论用什么工具、坐标的点击还是语言描述，都**无法自己给自己点“允许”**；同一确认授权只放行一条确定内容、确定代次的命令；本机与跨 VM 使用同一套可本地验证的机制，**不依赖跨机器时钟同步**。

#### 规范哈希 `cmd_sha256`（Python 与 Rust 字节级一致）

对以下固定字段构造 JSON 对象，**键按 ASCII 字典序排列**、紧凑无空白、UTF-8 原文（非 ASCII 不转义 `\u`，仅标准 JSON 转义引号/反斜杠/控制字符）：
- Python 参考实现：`json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")`。
- Rust：构造固定顺序已按字典序排好的数组序列化或自定义只转义 `"`、`\`、`\u0000`–`\u001F`（小写 hex）的字符串编码器，字段按字典序写 key，**通过一组共享黄金向量（含中文、emoji、`\n\r\t`、引号、反斜杠、`U+2028`、组合字符）在 CI 中断言 Python 与 Rust 输出字节完全相同**。

参与哈希的对象字段**恰好是以下 8 个键**（全部必填，类型固定；无元素命令时 `table=""`、`n=0`）：

```json
{
  "channel": "foreground",
  "cmd_line_sha256": "<64 hex：精确 line 字符串 UTF-8 字节的 sha256>",
  "epoch": 1,
  "n": 0,
  "revision": 1,
  "table": "",
  "task_id": 12,
  "view_key": 0
}
```

（上例仅示意键名与类型，真实值为实际参数；序列化时按键名 ASCII 字典序输出。）`cmd_sha256 = lowercase_hex(sha256(canonical_bytes))`。

- **为什么只选这 8 个字段**：`channel`、`line`（含精确坐标/文本/快捷键）、`element.table` 与 `element.n`（元素实例编号）已能唯一描述“做什么”；`task_id`、`epoch`、`revision` 绑定具体任务与代次（**任何改口或代次提升都会改变哈希，使旧确认自动失效**）。不把 `hwnd`/`pid` 等需要两端各自调用 Win32 查询得出的派生值放进跨端哈希对象，避免两端选窗口/取句柄时机差异造成误不匹配；窗口/进程身份一致性由客户端在动作前独立核对 `cmd.pid`/`pid_start`、元素重读、前台焦点与像素漂移检查保证。
- **大脑与两个客户端各自如何取得这 8 个字段**：
  - 大脑：在 `FastGate.ask` 发起确认时已知道全部 8 个值——`channel` 取 `view_session.current_route.channel`，`cmd_line` 取 `cmd.raw`（即调用 `_dispatch` 前经 `as_sent` 规范化后的 `send_cmd.raw`），`task_id` 取 `task.task_id`，`epoch` 取 `task.epoch`，`revision` 取 `task.revision`，`view_key` 取 `view_session.view_key`；`table` 与 `n` 在 `cmd.verb in ELEMENT_REF_VERBS` 时分别取 `cmd.args["table"]`（映射到哈希 JSON 键 `"table"`）和 `cmd.args["el"]`（映射到哈希 JSON 键 `"n"`），否则取 `""` 和 `0`。用它们算出 `cmd_sha256`（作为 `payload_sha256`）。
  - 确认 UI 客户端：直接从 `confirm.request` 消息字段取 `channel`、`cmd_line`、`task_id`、`epoch`、`revision`、`view_key`、`element_table`（映射到 JSON 键 `table`）、`element_n`（映射到 JSON 键 `n`）重算，断言等于消息里的 `payload_sha256`——证明展示给用户的 `cmd_line` 与哈希绑定的命令一致。
  - 目标执行机客户端：收到 `WireFastCommand` 后，从命令本身的 `channel`、`line`（重新计算其 sha256 得 `cmd_line_sha256`）、`task_id`、`epoch`、`revision`、`view_key`，以及 `element`（有则取 `element.table`/`element.n`，无则 `""`/0）重算 `cmd_sha256`——证明最终下发执行的 `line` 与用户批准的 `cmd_line` 一字不差。

#### 端到端确认时序（无跨机时钟依赖）

1. `FastGate.ask(self, cmd, verdict) -> bool`（`FastGate` 唯一覆写的方法；上游 `SafetyGate.finalize` 在 `v.action == "confirm" and self.live` 时 `await self.confirm(cmd, v)` 调它，此时**不持有任何 ResourceKey 资源锁与 lease**）调用 `ConfirmBroker.request_confirmation(task, view_session, cmd, verdict)` 并把返回的 `ApprovedConfirm | None` 判断为 `bool(result is not None)` 返回（若 `ConfirmBroker` 尚未写入 `approved_tokens` 则由本方法在返回 `True` 前写入 `approved_tokens[view_session.cmd_id]`；取消/异常路径确保清理临时项）：
   - `ConfirmBroker` 分配 `confirm_id = uuid4().hex`。本步固定参数取值来源（**全部显式来自已存在的字段，绝不臆造 `cmd.channel` 或 `cmd.element["n"]`**）：
     - `cmd_id = view_session.cmd_id`（本步消费者在进入 `_dispatch` 前已通过 `next_cmd()` 分配并固定；因同任务严格串行，本次确认与随后的 `execute` 之间不会有同任务下一条命令改写它）；
     - `channel = view_session.current_route.channel`（当前步路由结果，`route.py` 输出）；
     - `cmd_line = cmd.raw`（**`FastGate.ask` 收到的 `cmd` 就是 `run_step_batch` 传给 `Brain._dispatch` 的 `send_cmd = as_sent(cmd)`**——`as_sent` 在进 `_dispatch` 前已应用，`open` 裸域名已展开为 https 链接；随后 `_dispatch` 调 `self.executor.execute(_flagged(send_cmd, verdict), frame)` 时 `_flagged` 只 `replace` `args` 不改 `raw`，因此 `FastWireSink` 构造的 `WireFastCommand.line = wire_cmd_arg.raw` 与 `cmd_line` **逐字节相等**，执行前再断言相等兜底）；
     - `view_key = view_session.view_key`（本任务绑定视图）；
     - `element_table` 与 `element_n`：当 `cmd.verb in ELEMENT_REF_VERBS`（即 `{"el_press", "el_type", "el_focus"}`）时取 `cmd.args["table"]`（字符串）与 `cmd.args["el"]`（整数），否则固定取 `""` 与 `0`（注意 Python `Command.args` 中 `args["element"]` 是元素属性 dict 而非编号，编号键名是 `args["el"]`）；
     - `epoch = task.epoch`、`revision = task.revision`、`task_id = task.task_id`。
   - 用上述 `channel`、`sha256(cmd_line)`、`epoch`、`n`（即 `element_n`）、`revision`、`table`（即 `element_table`）、`task_id`、`view_key` 计算 `cmd_sha256`（即消息中的 `payload_sha256`，两者为同一个值，全文等价使用）。
   - 确定目标执行会话 `exec_session = task.session`（本命令实际发往的执行机 `FastSession`）。
   - 向 `exec_session` 用 `request_pend("cready:" + confirm_id, "fl.confirm.begin", 1.0, confirm_id=confirm_id, task_id=task.task_id, epoch=task.epoch, revision=task.revision, cmd_sha256=cmd_sha256, timeout_s=35)` 发出票据注册并等 `fl.confirm.ready`（超时 1s 或返回 `registered != True` → 取消确认返回 `False`，且视 `reason` 记录遥测；注意 `exec_session` 故障断开时 `request_pend` 返回 `None` 同样按未就绪处理）。
   - 选择 UI 会话 `ui_session`（按 E11：操作者在线交互 `app` 会话且声明 `"trusted_confirm"` 能力则选它；否则若 `exec_session` 自己有 `"trusted_confirm"` UI 选它；都没有 → 立即返回 False `confirmation_unavailable`）。
   - 在 `user_pending` 中存入 `PendingUserConfirm` 条目（`origin_session=ui_session`、`exec_session=exec_session`、`future` 等全部字段一次填齐），向 `ui_session` 发 `confirm.request`（字段严格按 §7.4 该表：`confirm_id`、`cmd_id`、`task_id`、`epoch`、`revision`、`view_key`、`channel`、`element_table`、`element_n`、`cmd_line`、`target_label`、`summary`（`describe_command(cmd)` + 风险理由，不含密码文本）、`payload_sha256`（= `cmd_sha256`）、`risk_reason`、`countdown_s`、`context_jpeg_b64`（可选，若跨机且可取则附执行机最近帧或目标区域裁剪 JPEG base64，失败则不附带，UI 照常显示文字））。
   - 等待 `confirm.reply`（超时 `countdown_s`，默认 30s；期间任何改口/Esc/任务取消/`frames_held` 触发 `ConfirmBroker.withdraw(confirm_id)`：原子地从 `user_pending.pop(confirm_id, None)`，若存在则向 `ui_session` 发 `confirm.withdraw` 并 `future.set_result(None)`——UI 客户端之后回的 `approved:false` 因 `user_pending` 已无此 `confirm_id` 而幂等忽略）。
   - 收到有效 `confirm.reply`（已在 §7.5 规则中核验 `user_pending` 条目存在、`origin_session is session` 并原子 pop）后：若 `entry.approved`（即 `approved is True`）为真 → 检查 `task.epoch == entry.epoch` 且 `task.revision == entry.revision`（若确认期间发生过改口代次已变，仍视为作废：发 `computer.input.cancel(cancel_scope="cmd", cmd_ids=[entry.cmd_id], min_valid_epoch=0, confirm_ids=[confirm_id])` 通知执行机作废票据并返回 `False`）；代次未变则将 `ApprovedConfirm(confirm_id=..., cmd_id=entry.cmd_id, cmd_sha256=entry.cmd_sha256, cmd_line=entry.cmd_line, epoch=entry.epoch, revision=entry.revision, view_key=entry.view_key if hasattr(entry, "view_key") else view_session.view_key, channel=view_session.current_route.channel, expire_t=...)` 存入 **`ConfirmBroker.approved_tokens[entry.cmd_id]`**，并令 `FastGate.ask` 返回 `True`。
2. **提供确认 UI 的客户端在本地做的事**：
   - **哈希核对**：从 `confirm.request` 的 `channel`、`cmd_line`、`task_id`、`epoch`、`revision`、`view_key`、`element_table`（填入 JSON 键 `table`）、`element_n`（填入 JSON 键 `n`）构造上述 8 键对象重算 `cmd_sha256`；若不等于消息中的 `payload_sha256`，立即回 `confirm.reply(approved=false)` 并显示安全告警，不弹允许按钮。通过后才允许用户点允许——保证用户看到的命令文本就是被执行端哈希绑定的命令。
   - 在 UI 本机弹原生确认卡：显示 `[目标: target_label]`、完整脱敏 `cmd_line`（换行截断显示前 400 字但保留完整哈希）、风险原因 `risk_reason`、倒计时进度条和“允许本次 / 取消”按钮（默认焦点在“取消”按钮上，防用户习惯性按回车误批准！按 Esc 永远取消；按 Enter 只有焦点显式在“允许本次”上才允许）。
   - **确认卡期间 UI 本机的前台输入静默保护**：当本客户端弹有任何一张 `confirm.request` 窗口期间，客户端本地**暂停向本机派发任何新的 `foreground` 注入**（`ui_input_hold` 本地标志——其他后台 `uia` 任务在别的进程仍可继续，不会干扰用户鼠标）；确保用户去点确认按钮时，本机 AI 不会移动系统光标把用户点击顶歪。
   - 用户在按钮上按下并抬起（同一按钮、弹窗显示 ≥250ms）：
     - 判定该点击不是 AI 自己点的：满足 **`!LLMHF_INJECTED`（物理硬件鼠标）** 或 **`dwExtraInfo != self.agent_nonce` 且点击前本地连续 ≥200ms 无任何 Agent 鼠标注入**（远控软件注入的用户点击满足后一条件，因为 UI 卡期间本机前台注入已暂停 ≥200ms；但模型若在别的任务里试图驱动本机光标来点确认，会因 `ui_input_hold` 暂停前台派发而无法注入；即便它绕过，200ms 内注入记录也会拒绝）。按下与抬起均通过验证才向大脑回 `confirm.reply{approved:true}`，否则 `false`。键盘确认热键 `Ctrl+Alt+Shift+Enter` 同理要求非自身 nonce 或注入静默窗口内，且只批准当前最前面那张确认卡（一次一张前序处理，多张卡排队显示）。
3. **目标执行机客户端收到 `WireFastCommand`（`confirmed=true`）时做的最终硬校验**（在 `FastWireSink` 对应目标机上，不依赖操作者机的任何时钟）：
   - 检查本地 `confirm_tickets` map 中存在该 `confirm_id`（由先前收到的 `fl.confirm.begin` 创建，未过期、未消费，且 `task_id`/`epoch`/`revision` 与命令完全一致）；
   - 用命令实际的 `line`、`channel`、`task_id`、`epoch`、`revision`、`view_key` 及 `element`（或 0/""）本地重算 `cmd_sha256`，断言**重算值 == `cmd.payload_sha256` == 该 `confirm_id` 票据里的 `cmd_sha256`**（这证明执行行与批准行一字不差）；
   - **本地 Agent 前台 HID 注入静默期证明（精确口径消除并发活锁）**：以客户端自己的单调时钟计算：
     `now_t - max(ticket.begin_received_at, client.last_agent_hid_input_at) >= 0.40`（秒），且 `now_t - ticket.begin_received_at <= ticket.timeout_s`（默认 35s）。
     其中 **`client.last_agent_hid_input_at` 只记录前台 `SendInput` 硬件输入（鼠标移动/点击/滚轮、键盘扫描码或 Unicode 注入）发生的本地时刻**（在每次 `SendInput` 实际提交记录批次时更新为该批提交时间戳），**不统计后台 `uia` 通道的 `Invoke`/`Toggle`/`SetValue` 或 `window_msg` 的 `PostMessage`**。理由（安全与活性双重证明）：
     - **安全不减**：模型要“替用户点确认按钮”或在确认窗口期间偷偷动鼠标键盘，唯一物理途径是前台 HID 注入（`SendInput` 移动光标点击按钮，或注入键盘触发按钮快捷键）——后台 UIA pattern 与 `window_msg` 一旦触及确认 UI 窗口会被下面 `protected_uia_windows` 硬规则直接拒绝（见下）。因此只要前台 HID 在窗口内注入一次，`last_agent_hid_input_at` 就会刷新，400ms 静默立即失败。而 `ui_input_hold` 又在确认卡展示期间暂停了本机新的前台派发，使本机前台 HID 天然保持安静。
     - **并发零活锁**：若把后台 UIA `SetValue` 也计入该计时器，另一个正在正常运行的后台 UIA 任务（每 200ms 填一个字段）会让本机确认永远凑不够 400ms、永远无法通过批准——引入死锁。改为只统计前台 HID 后，后台 UIA 任务照常并发执行而**不会重置**确认票据的 400ms 计时器，本机/VM 的确认在票据创建 400ms 后稳定可执行。
     - 人类用户（无论在本机还是通过远控软件注入）花几百毫秒看卡再点击的自然操作，本就不受这 400ms 限制阻碍（用户点击发生在 400ms 之后直接批准，400ms 内点击若焦点与按钮校验通过也可执行——400ms 限制约束的是 **AI 注入**不是人类，明确不要误写成“禁止用户 400ms 内点击”：只校验 `last_agent_hid_input_at` 的间隔，不校验用户鼠标间隔）。
   - **确认 UI 保护窗口集 `protected_uia_windows`（客户端本地硬编码不变量，与票据校验并列）**：客户端维护当前所有确认卡原生窗口的顶层 HWND 集合与本确认 UI 进程的 PID 集合。
     - ① **UIA 元素采集排除**：`ax.elements` 遍历树时跳过任何属于 `protected_uia_windows` HWND 或其根祖先 HWND 的子树（任何窗口若 `ProcessId` 属于本客户端确认卡窗口宿主进程且为顶层确认窗口，同样排除），`elements` 与 `offscreen` 永不包含确认按钮——模型在元素表里根本看不到“允许本次”按钮。
     - ② **`uia` / `window_msg` / `element` 命令执行前目标排除**：任何 `channel="uia"` 或 `channel="window_msg"` 或携带 `element` 的命令，在解析目标元素/窗口后检查其顶层 HWND（`WindowFromPoint`/`GetAncestor(GA_ROOT)` 或 UIA NativeWindowHandle）是否属于 `protected_uia_windows`（或目标 PID 等于确认卡窗口宿主 PID）——命中则**一律拒执行并返回 `not_dispatched, error="protected_window: confirmation UI cannot be automated"`**（`release_confirmed=true`，**即使 `confirmed=true` 也绝不放行**；为防试探重放，命中保护窗时若有对应 `confirm_id` 也把该票据作废删除）。这从物理上堵死“用后台 `uia` Invoke 或 `window_msg` `BM_CLICK` 去按确认按钮”的路径。
     - ③ **`fl.lease`/`foreground` 命令在确认卡显示期间**：由第 2 步的 `ui_input_hold` 本地标志统一拦截（`ui_input_hold` 期间客户端对所有非当前已批准确认命令的 `foreground` 命令一律在 lease 申请阶段返回 `granted:false`；而当前已批准、携带合法 `confirm_id` 与 `payload_sha256` 且通过 400ms 校验的那一条命令（例如用户批准模型去点某个桌面按钮）允许正常执行）。注意：这**只放行当前这一条通过验证的命令**，不是整条租约豁免，租约仍严格 1 命令 1 lease。
   - 全部通过 → 立即从 `confirm_tickets` map 删除该票据（**单次消费，永不重用**），执行这一条命令；任一失败 → 返回 `not_dispatched, error="confirm_mismatch"`（`release_confirmed=true`），并清除该票据。
   - 若该命令不是密码打字（密码打字前面已独立拒绝 `password_manual_only`）且通过上述全部验证，允许执行。

这套机制同时保证：
- 同一台本机上，模型无法自己点确认（点确认会触发 `last_agent_input_at` 更新使 400ms 静默失败，且 `confirmed` 哈希/票据不可伪造）；
- 远程 VM 确认显示在操作者电脑上时，操作者的鼠标点击作用在操作者机器上、不会注入到 VM，而 VM 的 AI 注入在确认期间若动了也会破坏 VM 本地 400ms 静默证明——两端都没有跨时钟依赖，也不依赖“模型猜不到 confirm_id”（confirm_id 本身还要通过本地票据验证）。

---

## 10. 语音前端、EarGate、规划器与改口状态机

### 10.1 屏幕采集、HUD 防入镜与帧流

沿用 v1 已验证设计（三级采集回退与零入镜三重保障）：

1. **三级采集自动探测与故障切换**：`DXGI Desktop Duplication` → `Windows.Graphics.Capture (WGC)` → `GDI BitBlt(CAPTUREBLT)`。DXGI `DuplicateOutput` 打不开时**立刻回退 WGC/GDI 持续抓帧**，绝不陷入 sayhand 的 500ms 死循环。切后端递增 `topology_rev`，所有基于旧 `topology_rev` 的命令在客户端拒 `stale_target`。
2. **窗口视图 fail-closed**：后台 `kind="window"` 视图用 WGC 窗口捕获（被部分遮挡也能拿到窗口内容）；窗口最小化或抓帧失败时报 `view_unavailable`，**绝不退成全屏截图把其他窗口内容发给模型**。纯 UIA 任务在窗口被遮挡但 UIA 树可读时可继续靠元素表工作（模型输入注明窗口被遮挡、优先 `press_element`/`type_element`）。
3. **HUD 零入镜三重保障**：
   - `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` 后立即用 `GetWindowDisplayAffinity` 校验真实值等于常量且返回成功；
   - 启动自检与显示拓扑变化自检：放置已知测试标记色块，抓帧解码比对像素，发现泄露立即切 `hide_during_capture`；
   - `hide_during_capture` 模式：抓帧线程内先隐藏 HUD 窗口 → 短等合成（实测毫秒数）→ 抓帧 → 立即恢复，并记录闪烁耗时指标；同时 FrameStore 差分永远掩掉最近画过标注的区域（含撤销后 500ms 余晖），防止自家动画误判屏幕未稳定。
   - **Live H.264 推流源与 VLM 截图源共用同一份“干净无 HUD 本地帧”**：保证 Live 看到的画面里也没有自家标注，不会把标注当成界面控件。

### 10.2 本地免费听觉前端（`sherpa-onnx` 流式 ASR 默认）、F8 PTT 与中文 EarGate

- **音频链路与隐私**：Rust `winlive` 用 `cpal`/WASAPI 采集麦克风并重采样为 **16kHz 单声道 PCM16LE**，按 40ms（1280 字节）通过二进制 `kind=2` 帧发往本机回环 Python 进程。**本地 ASR 在 Python 侧 `asr_local.py` 运行，音频不出本机、不花一分钱、不依赖任何外部语音 API**。
  - 采集线程 → `kind=2` WS 帧 → `FastSession` 接收二进制帧头 `kind==2` → 投入 `LocalASR` 的无界有上限队列（`queue.Queue(maxsize=200)`，满时丢弃最旧并告警防内存膨胀）→ `LocalASR` 专用识别线程执行 `stream.accept_waveform(16000, samples_float32)` 与 `recognizer.decode_stream(stream)`。
  - 识别器默认使用已下载模型的 **INT8 文件**（`encoder-epoch-99-avg-1.int8.onnx` / `decoder-epoch-99-avg-1.int8.onnx` / `joiner-epoch-99-avg-1.int8.onnx`），`tokens.txt` 为同目录 `tokens.txt`，`num_threads=2`，`decoding_method="greedy_search"`，加载前按 `asr_models_local.json` 清单逐项核对文件大小与 **SHA256**（不一致拒绝加载并给出清晰错误，绝不加载损坏或被篡改模型）。模型首次部署默认读 `.cache/models/asr_models_local.json`，打包后用配置 `asr.model_dir` / `asr.manifest_path` 指定。
- **增量 partial 与 utterance_id / 端点判定**：
  - 持续从识别器读取当前流文本（`recognizer.get_result(stream)` 的 `.text` 字符串——中英混排可能含少量空格，`EarGate` 处理文本时一律按中文汉字与标点规则处理，**绝不用 `len(text.split()) >= 4` 判断信息充分**）。
  - `heard_seq` 由 Python `LocalASR` 从 1 单调递增；`utterance_id` 规则：检测到新语音段开始（由上一静音段进入活跃语音）分配新 `utterance_id`（如 `"u_<seq>"`）；句中每次文本变化立即向 asyncio 主循环回调 `EarEvent(source="local_asr", text=累计文本, delta=新增后缀, is_final=False, heard_seq=...)`。
  - `is_final=True` 触发条件（三者先到者生效）：① 识别器内部端点检测 `recognizer.is_endpoint(stream)` 为真；② 句尾静音持续 ≥ `silence_s`（默认 **0.38s**，由 40ms 块静音能量/RMS 与识别器 `tail_paddles` 综合判断）；③ 收到 `fl.ptt.end` 立即 `input_finished()` flush 尾帧并强制产出该 PTT 段 `is_final=True`（`source="ptt"`）。最终段结束后重置新流，下一句话自动分配新 `utterance_id`。
- **PTT（按住 F8 说话，M2 核心交付）**：
  - 默认热键 **F8**（`hotkeys.talk` 可配），Rust 低级键盘钩子按住期间吞掉 F8 down/up（过滤长按 repeat），按下开始标记当前音频段为 PTT 段（Python 收到标记或按时间边界归入 PTT 流；松开发 `fl.ptt.end` 立即冲刷输出 final）。**PTT 产出的文本 100% `force_addressed=True`**（用户按了键就是明确对助手说，跳过任何“是否对我说话”门槛，同时仍过本地安全门、停止词与 `SafetyGate`）。
- **中文 `EarGate`（`ear.py`）与 `submit_user_input` 统一入口**：
  - 所有语音 `EarEvent` 与文字框 `fl.task.submit` 统一汇入 `FastCoordinator.submit_user_input(text, source, utterance_id, view_key, is_final)`。
  - 同一句合并：同一 `utterance_id` 的连续 partial 共享同一个 `task_id`，`task.voice_text` 始终取最新完整累计转写文本（而非拼接残片），`effective_text = task.voice_text + 额外补充输入合并`。局部残句（如 partial “北京明天的”）只更新该 `utterance_id` 对应任务的 `voice_text`，**绝不拆成新任务**；只有新 `utterance_id` 且非改口/补充才走分配规则。
  - 去重：同一 `utterance_id` 已执行过的本地即时命令（`instant` 指纹为规范化文本哈希）不重复执行第二次；已产生改口的旧 `heard_seq` 事件（`heard_seq < task.last_heard_seq`）直接丢弃。
  - 本地控制词（**精确短语或明确句首匹配，避免误伤日常句**）：
    - 取消：`"算了"`、`"取消"`、`"别做了"`、`"取消任务"`（精确或独立句）→ 目标活动任务进入 `state="cancelled"`，置 `cancelled=True`、`resumable=False`，递增 `epoch` 并发 cancel，**之后说“继续”绝不恢复**。
    - 暂停：`"暂停"`、`"停一下"`、`"先停"` → 活动任务转 `state="paused", pause_kind="pause", resumable=True`，冻结并释放前台输入；**“把停靠点改一下”不包含独立暂停词，绝不触发暂停**。
    - 恢复：仅精确短语 `"继续刚才的任务"`、`"恢复刚才的任务"`、`"接着刚才的任务"`（或显式 UI Resume 按钮）恢复 `paused` 且 `resumable=True` 的任务（`epoch+=1` 后从新 epoch 重新规划）。
    - 改口线索：句中/句首出现 `"不对"`、`"改成"`、`"换成"`、`"不是这个"`、`"我是说"`、`"重新"` 且当前该 target 有唯一活动（或可匹配唯一标题）的任务 → 合并进该任务并调用 `revise_task(task, new_effective_text, hard=True)`（`epoch+=1`、`revision+=1`）。
  - 打字合并规则（与 v2 已批准规则一致）：`fl.task.submit` 文本若明确补充/回应唯一处于 `waiting_user`/`waiting_screen`/`waiting_confirm` 状态的任务（如模型问尺寸后用户输入 `"13寸"`）→ 合并进该任务 `extra_text_inputs`、`revision+=1`；含修订线索且唯一匹配活动任务 → 合并并 `revise_task`；否则新建 `TaskContext`（新 `task_id`）交由资源调度器并行或排队执行。

### 10.3 流式行语法规划后端（`planner_http.py` + `line_rules.py`）

- **协议选择**：OpenAI 兼容 **`POST {base_url}/chat/completions`**，`stream: true`、`stream_options: {"include_usage": true}`，使用上游已 pin 的 `httpx==0.29.0`（`httpx.AsyncClient` HTTP/1.1 keep-alive 连接池，`max_connections=16`、`max_keepalive_connections=8`、`keepalive_expiry=120`、`timeout=httpx.Timeout(connect=3.0, read=20.0, write=5.0, pool=3.0)`）。**不传 `tools`、不传 `response_format`**，模型直接输出纯文本动作行。
- **短别名压缩输出 token（`line_rules.py`）**：
  - 允许模型使用短动词（节省解码 token 即缩短首行延迟）：`c`→`click`、`d`→`double`、`t`→`type`、`p`→`press`、`s`→`scroll`、`o`→`open`，也允许完整动词名。规范化只对**单行首个非空白 token 精确等于别名时**替换前缀（绝不动引号内的用户文本），然后交由上游 `LineParser(width=basis.width, height=basis.height, space="pixels", elements=basis_table)` 处理。
  - 上游 `LineParser` 已原生跳过 `<think>...</think>` 块、markdown 围栏标记与空行；SSE 读取层**额外直接丢弃 `delta.reasoning_content`（Kimi 的 2–15 个思考 token 不会进入解析器）**。
  - `LineStream` 流式包装器记录 `prose` 增量：对非空非注释的普通散文行，若出现在**尚未产出任何合法 `Command` 之前且本批散文行数 ≤1** 可容忍丢弃（模型偶发“好的：”前缀）；一旦已产出 ≥1 个 `Command` 后出现散文/白名单外违规行，立即停止本批后续命令接收（关闭该流），把已产生步骤执行完进入下一轮看新图——绝不把散文后半句误执行。
  - 放行动词硬白名单：`press #N`/`click #N`（`el_press`）、`type #N`（`el_type`）、`focus #N`（`el_focus`，仅前台路由）、`click`/`double`/`scroll`/`drag`/`move`（`move` 仅前台）/`type`/`press`（不含 `#`）/`open`、本地分流 `say`/`note`/`done`/`inspect`/`wait`（`wait` 拦截为本地锁外 `LocalPause(min(ms,500))`）及 draw 动词；**硬禁 `hold`（除内部 release）、`point`（任何形态）、`copy`、`task` 与其他动词**。
  - 打字分片：L0 本地 `type_text`/`type_element` 文本切 ≤100 字片段；L1 模型写的 `type`/`type #n` 单行文本若 >100 字判违规不执行（提示模型单行 ≤80 字），入队前再对 `type` 与 `el_type` 统一做 `len(text) <= 100` 断言兜底（上游 `_type_too_long` 只查 `type` 不查 `el_type`）。
- **消息结构与提示词缓存（`prompts.py` + `build_messages`）**：
  - 消息顺序严格为：`messages[0] = {"role":"system", "content": SYSTEM_PROMPT_LINE}`（**字节恒定常量**，含全部行格式说明与固定示例，跨任务/跨轮永远不变，最大化命中 `prompt_cache_hit_tokens`）；`messages[1]` 为单条 `user` message，`content` 为多模态数组 `[{type:"text", text: 任务上下文文本}, {type:"image_url", image_url:{url:"data:image/jpeg;base64,..."}}...]`（图片放数组**最后**，JPEG 质量 70、长边 ≤1024；第一张为最新 basis 截图，若有 `inspect` 产生的局部放大图最多再附 2 张并说明坐标系）。
  - 任务上下文文本包含：用户当前完整目标 `effective_text`、本任务目标窗口/应用身份、当前元素表精简行（`basis_table.lines(space="pixels", limit=80)`，空表时明确写“当前无可用元素表，坐标为截图 JPEG 像素”）、最近 8 条真实已执行回执摘要（来自 `commit_log`：`line (outcome, error?)`，密码打字内容永不写入回执文本）、`notes` 要点。**每次请求完全自包含**，不依赖服务端 `previous_response_id` 或任何会话状态，因此任何 OpenAI 兼容端点都能直接跑、任何改口/重发都不会遇到 `tool_calls` 配对错误。
  - `SYSTEM_PROMPT_LINE` 核心指令（原文固定入 `prompts.py`）：只输出动作行（每行一条，禁 markdown/解释/编号列表）；优先 `press #N`/`type #N` 元素指令（`type #N` 是追加文本，如要清空先聚焦后 `press ctrl+a` 再 `type` 或按模型判断清空方式——注意 `type #N` 是 `SetValue(current+text)` 追加语义，对需覆盖的普通字段可用 `click` 聚焦后 `press ctrl+a` 再 `type "..."`；提示词明确写出这一区别防止字段叠加错字）；坐标基于所附 JPEG 像素；打开新应用/新网页（`open`）后**结束本批等看新截图**再打字点击；密码框绝不输出密码内容只写 `say` 请用户本人手输；每批输出 1–6 个连续确定性步骤；任务全部完成写 `done "摘要"` 并结束；需要用户补充信息/选择/手输密码时写一行 `say "要说的话"` 结束本批（本批若只含 `say` 或以 `say` 收尾且无后续步骤，任务转入 `waiting_user` 等待用户下一句）。
- **错误、超时与退避**：429 / 502 / 503 / 504 或连接超时按指数退避 + 抖动重试（1s→2s→4s，最多 3 次），**每次重试前检查 `task.epoch` 与 `plan_round_id` 是否仍然有效**（已过期直接放弃不重试）；单次流超过 `request_timeout_s`（默认 12s）未完成或连接断开视为该 lane 失败。Key 鉴权失败（401/403）立即报错并停止该任务重试，日志只记状态码绝不打印请求头。

### 10.4 双模型极速竞速、对冲与说话快照投机预规划（L2）

- **策略参数（`FastLaneConfig`）**：
  - `planner_model_primary: str = "kimi-k3.2-flash"`，`planner_effort_primary: str = "low"`；
  - `planner_model_secondary: str = "deepseek-v4.1-flash"`，`planner_effort_secondary: str = "none"`；
  - `planner_strategy: str = "race"`（`"race"` / `"single"` / `"hedge"` 可配，M0/M2 基准后也可按用户配置切换）；`planner_hedge_after_ms: int = 800`；`planner_first_line_timeout_s: float = 5.0`。
- **统一胜者流模型（race / hedge）**：
  - 两条 lane（A=primary、B=secondary）并发向同一 `base_url` 发 SSE，各自独立 `LineStream` 解析与行合法性预检，把完整合法 `Command`（或 `LocalPause`/`done`/`say`）放入共享 `asyncio.Queue`（带 `lane_id` 标签）。
  - 消费者侧的 **`Intake` 入口为所有 lane 共享同一份 `b` 与 `basis_table`**，但对候选流先做过闸：某条 lane 产出第一个通过白名单、`route` 与 `assess` 预评估非 `deny` 的完整候选步骤（若为 `say`/`done` 也算有效收尾候选）即**锁定为本微批唯一 `winner_lane`**；其他 lane 立即标记 `fenced=True` 并异步关闭其 HTTP 响应与取消读取 task（关闭 TCP 连接让对端停止推送，**败选流的任何后续 delta 到达时因 `fenced`/`plan_round_id` 不匹配被直接丢弃，执行数为 0**）。
  - 锁定胜者后，**胜者流后续产出的行继续进入同一条流式微批队列**（不另起请求）；若某 lane 在首行阶段直接失败（HTTP 错误或超时）而另一条仍在跑，另一路不受影响继续竞争。
  - `"single"` 策略只启动 primary 一条 lane，行产出即入队（最快节省池额度）。`"hedge"` 策略先启动 primary，仅当 `hedge_after_ms` 内未产生首个有效候选时才启动 secondary。
  - 全局并发槽：`asyncio.Semaphore(6)` 控制所有在飞 SSE 请求总数（`race` 每轮占 2 个槽），超限时排队而非无限并发冲击 `wb_proxy`。
- **说话快照投机预规划（“边说边控”核心加速）**：
  - 当本地 ASR 持续输出 `partial`（`is_final=False`）且文本包含明确动作意图、非纯残句（长度 ≥4 个汉字、距上次 partial 文本更新静默 ≥350ms、距上次投机请求 ≥900ms）、任务当前无在飞主规划流且全局并发槽空闲时，用当前 `task.effective_text`（partial 快照 `snapshot_text`）+ 当前最新截图/元素表发起一次 `plan_stream` 投机规划，打标 `plan_round_id = spec_<hex>` 与 `snapshot_epoch = task.epoch`。
  - 投机流的首个合格步骤先过 `Intake` 预评估（可立即执行低风险的 L0 可逆准备如 `open`/聚焦/滚动，**裸打字仍受 provisional 挂起保护**）；当用户说完（`is_final=True`）且**最终文本仍以 `snapshot_text` 为前缀或文本归一化相似度 ≥0.85 且不含改口反转词**时：保留该投机流继续作为当前微批的规划流（用户后半句还在说的时候模型已经替他想好了开头，实现真正的“边说话边操控”！）；若不匹配（用户改口或语义反转）→ 立即 cancel 并关闭投机流，`epoch`/`revision` 递增后按最新完整文本重新发起正式规划。
  - 投机请求受 `budget` 约束：每任务投机请求数不超过主规划请求数的 50%（滚动窗口统计），防止持续说话刷爆额度。

### 10.5 本地确定性改口、取消与任务主循环（替代 OpenAI `response.steer`）

- **FastTask 主循环（`FastCoordinator._run_task_loop(task)`）**：
  - 每个任务由一个常驻 asyncio 任务驱动，状态字段在 `TaskContext` 中，`task.state` 取 `"queued"|"planning"|"executing"|"waiting_screen"|"waiting_user"|"paused"|"done"|"cancelled"|"failed"`（对应推送 `task.updated`）。
  - 循环步骤：检查 `task.state` 与取消标记 → 若 `queued`/`executing`/`planning` 可运行：取任务当前视图最新截图作为 `basis_frame`（若 ring 内最新帧距现在超过 1.5s 或缺图，主动发 `fl.task.capture_now`？不新增协议消息——向客户端发 `ax.query` 触发一次 UIA 刷新并向客户端已有的定时帧流等待下一帧，最多等 500ms；客户端本身以 ≥5fps 持续推流保证 basis 新鲜），并获取 `basis_table`（`element_store.wait_for(frame.seq, w, h, timeout=0.08)`）→ 快照 `epoch`/`revision` → 根据本轮来源选择 L0 本地输入队列或 L1 `LinePlanner` 流式规划，调用 `run_step_batch` 边生成边执行 → 结束后按微批结果分支：
    - 任务 `state == "done"` 或 `"cancelled"` 或 `"paused"` → 退出本循环（`paused` 保留任务记录，待显式 resume 唤醒时重入主循环）。
    - 任务转 `waiting_user`（模型写了 `say` 收尾询问或遇到 `password_manual_only`）→ 挂起 `await task.wake_event.wait()`（带超时心跳），收到用户合并补充输入（`submit_user_input` 规则 2 会 `wake_event.set()`）后清空事件重新进入规划。
    - 检测到 `task.epoch != snap_epoch` 或 `task.revision != snap_revision` 或 `task.plan_round_id != snap_round`（发生了改口/取消/抢占）→ 立即开始下一轮（若未 `cancelled`/`paused`）用最新 `effective_text` 与新截图规划。
    - 正常微批跑完但模型未写 `done`（既没 `done` 也没停在 `say`/`waiting_user`）→ 直接带着刚执行后的新截图与刚写入的 `commit_log` 回执进入下一轮规划继续推进（多轮自主闭环，直到 `done` 或达 `max_task_seconds`/`max_task_turns` 安全上限）。
- **`revise_task(task, new_text, hard: bool, reason: str)`（改口唯一入口，纯本地同步临界区 + 锁外取消）**：
  1. 在 `asyncio.Lock`（不跨任何网络 await）内同步完成：`old_epoch = task.epoch`；`task.epoch += 1`；`task.revision += 1`；`task.plan_round_id = "pr_" + uuid4().hex`；写入新目标文本（硬改口/替换规则由调用方算好 `effective_text` 传入；补充场景 `extra_text_inputs` 已先更新，由 `task.effective_text()` 属性汇总）；记录 `task.interrupt_requested_at = loop.time()`。
  2. 锁外立即执行（不等任何模型）：遍历 `task.active_abort_handles`（当前任务所有在飞 HTTP 流的中止回调与 `FastTaskBrain` 引用）调用本地 abort（关闭 `httpx` response + cancel reader task，以及 `b.interrupted.set()` 使 `_dispatch` 内部走上游 `_skip_stopped` 回滚）；向目标客户端发送 `computer.input.cancel(cancel_scope="task", task_id=task.task_id, min_valid_epoch=task.epoch, min_valid_revision=task.revision, confirm_ids=[本任务所有未答 confirm_id])`；调用 `ConfirmBroker.withdraw_for_task(task.task_id)`；对活跃前台 lease 发 `fl.lease.close`。
  3. 客户端收到 `min_valid_epoch` 后立即 `max` 收敛 `max_epoch` 并中止本地未注入步骤，**旧 `epoch` 的任何迟到命令在客户端本地 `cmd.epoch < max_epoch` 判断中被永久拒绝**，新 `epoch` 命令可正常执行——数学上不存在“取消后旧命令继续执行”或“新命令被旧 floor 卡死”。
- **前台/全局 `computer.input.nack` 分级处理（客户端上报接管与 Esc）**：
  - `scope="escape"`（客户端钩子 1s 内两次 Esc）：客户端已本地停手与杀 UIA 请求、释放按键；Python `FastCoordinator` 遍历该 `target_id` **所有非终态任务（包括已 `paused` 的任务）**，每个 `task.epoch += 1`、`revision += 1`，全部置为 `state="paused", pause_kind="escape", resumable=True`（均发 `computer.input.cancel(min_valid_epoch=新epoch)`），撤回所有确认卡，客户端本地清空未终态任务 `awaiting_esc_cancel` 后由新 epoch 显式恢复。客户端 `awaiting_esc_cancel` 集合与 150ms 窗口规则与 v2 §8.6 保持一致。
  - `scope="user-input", namespace="foreground"`（用户物理或远控鼠标点击/按键/滚轮接管）：只把当时正在使用 `foreground` 或持有前台 lease 的任务 `pause_task(task, "user_takeover", resumable=True)`（`epoch+=1` 并 cancel、关其 lease 与确认卡）；**纯后台 UIA/`window_msg` 任务完全不受影响继续跑**（与 L0/L1 后台不占前台特性一致）。`user_input_seq` 幂等去重（同一 `user_input_seq` 重复收到只处理一次）。
  - `scope="permission"`：将对应目标任务的 `mode_ceiling` 本地降级或暂停当前无权限任务并回报用户。

### 10.6 L0 本地反射与中文即时宏（零 LLM 极速第一来源，绝不绕过安全门）

- **核心原则**：L0 是**跳过 LLM 规划器、直接产出标准 Freefall `Command` 的输入源**，产出的每条 `Command` 照样进入同一个 `Intake`（`parse_line` / 已构造 `Command` → `route.py` → `b._plan` → `FastGate.assess` → `Brain._dispatch` → `gate.finalize` → 确认流程 → `FastWireSink`）。**它与 L1 模型步骤的唯一区别是“谁想到这一步”，安全门、资源锁、确认卡、回执账本 100% 相同。** 因此即便用户说“点提交”被本地直点匹配到，`SafetyGate` 仍会弹出确认卡，绝不自动放行危险动作。
- **触发时机（`reflex.py`）**：对每条 `EarEvent`（本地 ASR partial 或 final、PTT final）与 `fl.task.submit` 文本按下列通用正则模板匹配（全部是参数化的句法模板，绝非匹配固定测试句答案）：
  1. **控制指令**：暂停/取消/恢复严格词表（见 §10.2）。
  2. **打开目标模板**：`^(?:请|帮我|麻烦)?(?:打开|启动)([一-龥A-Za-z0-9._\-\s]{1,30})$`（排除否定词“不要打开/别打开/关掉”）→ `open "<目标>"`（走 `foreground` `ShellExecuteExW`，10s 内 `committed_open_targets` 去重）。
  3. **滚动模板**：`^(?:请|帮我)?(?:往|向)?(上|下|左|右)(?:面)?滚(?:动)?([一二三四五六七八九十百\d]+)?(?:格|下|屏)?$`（也支持“滚动一下/往下滚”默认 3 格）→ 构造 `scroll X Y 0 DY`（`DY` 按 `direction` 与 `120*格数` 计算，在当前鼠标位置或屏幕中心滚动，前台单步执行）。
  4. **屏幕元素直点模板（`Resolver` 唯一匹配）**：`^(?:请|帮我)?(?:点击|点一下|点|按一下|按)([一-龥A-Za-z0-9]{2,16}?)(?:按钮|选项|图标|那个|这个)?$`（捕获名 ≥2 字；或单字仅限明确按钮词典“好/是/否”且精确命中）→ 在当前 `basis_table` 中筛 `enabled != False`、非密码、`role in ("button","link","tab","menuitem","checkbox","radio")` 的元素，名称规范化（去空白引号、全角转半角、去尾部无意义空格）后与捕获词做**相等匹配**，无相等匹配再退化到唯一前缀/包含匹配：**仅当候选恰好 1 个时**生成 `press #n` 走 `run_step_batch`；候选为 0 或 >1 个时返回 `None` 交给 L1 模型看屏幕与候选决策，绝不乱点。
  5. **文本输入模板（防半截话入框）**：`^(?:帮我)?(?:输入|填写|填上|打进)(?:内容)?[：:，, ]?(.+?)(?:然后)?(回车|按回车)?$`：**仅当 `is_final=True` 或 `source in ("ptt", "text")`**（partial 绝不用此模板打字，防把没说完的半句话写进文档）→ 生成 `type "<捕获文本>"`（≤100 字自动分片）与可选 `press Return`（`Return` 若命中聊天发送 floor 照样弹确认）。
- **partial 抢跑与防误触**：
  - 允许 partial 触发本地反射的条件：控制取消/暂停词**立即执行**（安全词越快越好）；`open`/滚动/唯一按钮直点要求该匹配模板完整闭合且文本连续静默 **≥120ms**（`last_partial_change_t` 距今 ≥120ms，即“词稳定”）才触发，且同一 `(utterance_id, reflex_fingerprint)` 只执行一次。用户接着往下说长句时，若只是继续补充修饰目标（同一 `utterance_id`），进入规则 2/4 的 `extra` 合并；若是明确改口词，走 `revise_task` 取消后续。

### 10.7 自包含上下文、辅助视觉放大与预算护栏

- **自包含上下文天然压缩**：由于每次规划请求只携带 `[固定 system] + [当前目标 + 最近 8 条脱敏执行回执 + notes 要点 + 当前 ≤80 行元素表] + [1 张最新截图（+最多 2 张局部放大裁剪图）]`，历史截图与历史完整对话从不累积，token 预算恒定可控（默认约 1200–2500 prompt tokens + 1 张图），无需任何远端上下文重置或 compaction API，天然兼容前缀缓存与即时改口。
- **局部放大（替代 `look_closer`）**：模型可直接写 `inspect X Y W H`（上游原生行）：`Brain._dispatch` 自动从 `basis_frame` 裁剪放大存入 `b.extra_images`，本微批结束后若任务进入下一轮且 `extra_images` 非空，把最新 1–2 张放大图附在下次请求的 `image_url` 数组末尾（提示文本标明“附图为局部放大裁剪，坐标坐标系为原全屏坐标而非放大图像素坐标——请用原全屏像素坐标点击”以防坐标系混淆；因此更推荐模型直接用 `press #n`/`click` 在原图坐标系操作，提示词默认引导元素编号优先）。
- **预算与并发护栏（`budget.py`）**：
  - 全局在飞模型 SSE 请求 `asyncio.Semaphore(6)`；每任务默认最多 1 个主规划流组（race 算 1 组占 2 个全局槽）+ 最多 1 个说话快照投机流。
  - 三级额度记账（单位优先取响应 `usage.credit` 实值，缺失时按 `estimated_credit_per_call` 默认 `0.01` 记）：`task_credit_limit`（默认 20.0 池 credit/任务）、`session_credit_limit`（默认 200.0 池 credit/小时，滚动 1 小时窗口统计）以及 Live 不用故无 Live 分钟费；超限停止新发模型请求，任务转 `paused`（`pause_kind="budget"`？`task.updated` 的 `pause_kind` schema 枚举已有值不含 `budget`——使用 `"pause"` 并在 `progress_text` 写明“额度已达上限，请调整或恢复”），同时安全释放全部 Agent 按键。
  - 遥测日志只记耗时、token 数、cache hit 数、credit 数值、步骤状态码与长度，**绝不记录 `type` 原文、密码值或 API key**。

## 11. 性能预算、延迟目标与成本护栏

> **基线说明**：模型经 `http://127.0.0.1:18888/v1`（本机 `wb_proxy`）调用，推理在 `wb_proxy` 上游账号池服务器完成。下表“V1 验收门槛”是在本机网络到 `wb_proxy` 正常（本地往返 ≤10ms、上游服务无拥堵）条件下的工程验收线；每次报告必须同时给出实测分解（ASR partial 延迟 / 本地反射规则耗时 / HTTP 首字节时间 / 首个完整动作行 TTFCL / 安全门预评估耗时 / 客户端 lease 等待与注入耗时 / 事件 settle 耗时 / `prompt_cache_hit_tokens`），严禁用模拟桩延迟冒充真实模型延迟。

| 指标 | 公开参考基线 | V1 验收门槛（真实本机实测） | 冲刺观察目标 | 计时边界 |
|---|---|---|---|---|
| 非自身键鼠接管到本地停止 OS 注入并松键 | sayhand 5ms 轮询 | **p95 ≤ 25ms**（普通 IL 窗口） | ≤ 12ms | 外部非 `EVENT_TAG` 注入进入钩子时刻 → 执行器记录最后一次注入结束并完成 release 的时刻 |
| 自身/远控/外部输入区分 | sayhand 不区分远控 | 混合注入各 500 次：**0 误判** | 0 | 带 `EVENT_TAG` 的自身注入与外部进程非该 tag 的 `SendInput` 事件 |
| **L0 本地反射执行延迟（不经 LLM）** | Freefall 模拟即时 23–27ms | 本地文字输入或 ASR partial 词稳定就绪 → 首个本地 OS 注入 **p50 ≤ 60ms，p95 ≤ 120ms**；中文白名单外误触发 **0 次** | p50 ≤ 35ms | 本地触发时刻（`reflex` 判定完成）→ 客户端首条 OS 注入完成回执时刻（不含语音本身说的 1–3 秒发音时长，单独列出“从起音到动作”总时长） |
| L0 本地反射整句语音响应（真实声学起音→首动作） | — | 短指令（“打开记事本”/“往下滚”）在起音后 **p50 ≤ 1.5s** 内开始动作（边说边动） | p50 ≤ 1.0s | 合成语音波形播放首采样时刻 → 首个本地反射动作回执时刻 |
| **L1 模型规划首完整动作行投递**（Kimi `low` / DeepSeek `none` / 默认 `race`） | sayhand 自测 GPT Fast 0.75–0.85s（不同端点不可直接比） | 默认 `race` 在 `local-relay` 正常基线下 **p50 ≤ 1.8s，p95 ≤ 3.5s**（小上下文 ≤2000 prompt tokens） | p50 ≤ 1.25s | 本地提交首个 `chat/completions` 字节时刻 → 客户端收到首条已通过安全门动作并注入的时刻（**单独列出纯模型 TTFT 与 TTFCL 作对照基线**） |
| 同微批后续连续确定步骤间隔 | sayhand 模拟键盘批 9 点 2.6s | 快速连续步（非 `open`/页面加载）平均间隔 **≤ 250ms**（不含应用自身加载 >250ms） | 平均 ≤ 150ms | 相邻命令客户端 `at` 差（`LocalDecider` 零网络预评估 + 事件驱动短 settle 锁外执行） |
| 改口本地冻结生效 | sayhand 本地立即 interrupt | 本地安全词/文字改口冻结未执行队列 **≤ 25ms**；改口信号到客户端 `max_epoch` 生效 **≤ 80ms** | ≤ 10ms / ≤ 40ms | `revise_task` 入口时刻 → 客户端确认 `computer.input.cancel` 后停止旧代次派发的时刻 |
| 改口后新方案首步投递（`race`） | — | 网络正常下 **p50 ≤ 2.2s，p95 ≤ 4.0s** | p50 ≤ 1.4s | 改口文本提交时刻 → 新 `plan_round_id` 首个动作客户端回执时刻 |

**成本与速率护栏（`budget.py` 硬实现）**：
- 全局在飞 SSE 请求 `asyncio.Semaphore(6)`；每任务并发投机不超过主请求数的 50%（滚动窗口）；`daily_credit`/`session_credit`/`task_credit` 三级额度上限，超限停发新模型请求并安全释放按键。
- 429/5xx 指数退避加抖动（1s→2s→4s，最多 3 次），每次重试先核对 `epoch` 与 `plan_round_id` 未过期。
- 日志只记长度、类型、耗时、token 数、cache hit、credit 数值与错误码，**绝不记录 `type` 明文、密码与 API key**。

## 12. 测试与验收计划

### 12.1 上游回归与协议契约测试（每次 CI 必跑）

- 上游 Python pytest（Windows 可运行部分全跑，记录跳过项及原因）与 `tests/test_protocol_spec.py` **必须原样全绿**（我们没改 `freefall-protocol.v1.json`、Swift `Protocol.swift` 或 `/v1/session` 行为）。
- `clients/` 下 `cargo test --workspace --locked`（设置短 `CARGO_TARGET_DIR`、PATH 加 VS CMake）通过，含现有 `core/windows/protocol/brain` 全部测试。
- FastLane 协议 `protocol/fastlane-protocol.v1.json`：
  - Python `tests/fastlane/test_protocol.py` 校验 schema 自身合法（draft 2020-12）、文档中所有示例全部通过校验、构造序列化-反序列化往返一致；
  - Rust `winlive` 的 `proto.rs` serde 结构测试：**读取同一个 `fastlane-protocol.v1.json` 中的所有 examples 逐条反序列化为对应 Rust 类型再序列化回 JSON，断言与原 JSON 语义相等（含 `additionalProperties:false` 拒绝未知字段测试）**——Python 和 Rust 共同以 JSON Schema 文件为唯一真相，不需要手动对齐列表；
  - 跨语言 canonical hash 黄金向量测试（中文、emoji、引号、反斜杠、控制字符、U+2028 等 ≥30 条固定向量），Python 输出 hash 与 Rust 输出 hash 逐字节一致。

### 12.2 离线状态机、并发与安全单元测试（无网络模型调用、不动真鼠标）

1. **行流解析与短别名 fuzz**：`LineParser` 配合 `line_rules.py` 做随机 1–7 字节切片 1000 次 fuzz：每行恰好解析一次、转义引号与嵌套括号不误判、未换行的最后一行半截 `type` 在 `finish()` 前不作为流式行输出（HTTP 流若被截断，最后一行未以 `\n` 结尾直接丢弃）、白名单外动词（`hold`/`point`/`copy`/`task`）全部拒绝、短别名 `c/d/t/p/s/o` 只替换行首动词不碰引号内文本、`type` 与 `el_type` 超 100 字拒绝；含 `\r\n`、中文、emoji、连续反斜杠的文本经 `quote` 生成后解析还原 100% 相等。
2. **假 HTTP SSE 服务器测试（`LinePlanner` 用真实 `httpx` 连本地 asyncio TCP 假服务器）**：
   - 断言请求体 `model`、`reasoning_effort`（`low`/`none`）、`stream: true`、无 `tools` 字段、Authorization 头存在（测试只用假 key）；固定 `messages[0]` system 字节跨多轮完全一致、图片放在 `user.content` 最后、`max_tokens` 有上限；
   - `race` 策略下 A 流先吐首行后 B 流后续内容**零执行**（B 的 HTTP 连接被主动关闭，假服务器观察到连接断开）；A 流先出散文/拒绝行而 B 流先出合法行时 B 获胜；
   - `single` 只发 1 个请求；`hedge` 在 `hedge_after_ms` 内 A 已出有效行时不发 B，A 不出时按时补发 B；服务端截断（未发换行就关闭 TCP）时未闭合最后一行不执行；429 触发退避且改口后不再重试旧 `epoch`。
3. **改口与取消状态机 + 事件交错 Fuzz（≥5000 随机种子）**：
   - 确定性 5 时点取消剧本：SSE 请求发出后首字节前、首行到达后尚未 `_dispatch` 时、`_dispatch` 确认卡挂起时、打字注入中途（客户端回 `partial`）时、微批 settle 等待时，各注入 `revise_task`、`cancel`、`pause`、Esc、物理用户 `nack`；
   - 随机 fuzz 事件流交错插入迟到 ack、`partial`/`uncertain`/`not_dispatched` 回执、重复 `computer.input.cancel`、乱序旧 epoch 命令、`user_input_seq` 重复 nack、Esc Esc、新任务创建。每个种子结束断言：
     - 注入命令均满足客户端本地代次 floor（或在 cancel 生效前已合法开始并如实回执）；
     - **没有任何两个 `foreground` 执行区间重叠**；**没有任何同一 `(pid, pid_start)` 的两个 `uia`/`window_msg` 区间重叠**；跨不同 PID 的后台区间**确实发生过重叠**；
     - 同一任务重复 cancel 后客户端 `max_epoch` 等于最新合法 floor，新 `epoch` 命令正常执行（不僵死）；
     - 只有 `plan_round_id == task.plan_round_id` 的步骤被送入执行器；被 fence 的旧流后续步骤执行数为 **0**；`cancelled` 任务收到“继续”后绝不复活。
4. **锁外确认与锁内释放测试**：
   - 任务 A 在确认请求挂起期间，任务 B（另一 PID UIA）在 0 锁等待下跑完，无 `ResourceKey` 锁被 A 持有；
   - 未回 `release_confirmed=true` 时 Python **绝不释放**对应 `ResourceKey` 锁（直到收到该标记或主动断开 WS）；前台 lease 客户端失联不回 `fl.lease.closed` 时只在主动断开 WS 后释放 `fg` 锁。
5. **上游安全门全链路 parity 与密码/确认测试**：
   - 上游 Send/Delete/Pay/Credentials、聊天框 Return 发送 floor、Tab 逃逸、无表盲点 `_blind_commit_verdict`、二次发送 `_resend_verdict`、`hold` 修饰键组合用例在 `FastTaskBrain + FastWireSink` 假客户端上跑：裁决结果与上游 `Brain` 一致；需要确认的步骤在合法 `confirm.reply(approved=True)` 前发往执行机非预览 `computer.commands` 次数为 **0**。
   - 密码：`role="password"` 的 `type`（含 `confirmed=True`）返回 `password_manual_only` 且不进入 `secure_field` 重打分支，密码值不出现在任何 prompt/回执/日志。
   - 确认安全：伪造/跨会话/重放 `confirm.reply` 被拒；缺有效 `fl.confirm.begin`、400ms 前台 HID 静默不足、`line` 改动一字导致 `cmd_sha256` 不符、票据二次重放 → 客户端全拒 `not_dispatched`。
   - `protected_uia_windows`：确认窗口不进 `ax.elements`，对其 `uia`/`window_msg` 动作一律拒 `protected_window`（含 `confirmed=true`）。
6. **EarGate 与 L0 反射中文测试（泛化措辞与负例）**：无空格中文触发；同 `utterance_id` partial 合并同一任务不拆单；“搜天气”+partial“北京明天的”合成完整目标；provisional 裸打字挂起而 `open`/滚动/唯一按钮直点在静默 120ms 后执行；“往下滚”重复 partial 只执行一次；“把停靠点改一下”不停顿；“算了”取消后说“继续”绝不恢复；“继续刚才的任务”精确恢复可恢复任务；`"13寸"` 合并进唯一等待任务；同一意图 ≥10 种不同自然说法改写验证泛化，负例（“不要打开记事本”“把停靠点改一下”）0 误触；`Resolver` 多候选时不猜点。

### 12.2.1 通用性与“反特判”验收硬规则（对应人类伙伴明确要求）

- 真实模型端到端测试任务中的**关键参数在运行时随机生成**（如计算器随机整数乘法、记事本随机 token、随机命名的临时按钮），测试根据随机参数计算期望值；产品代码与夹具不含这些随机值的分支。
- 同一目标用 ≥3 种不同自然措辞下达，且在 ≥2 个不同应用/窗口布局（如记事本、计算器、自定义测试窗）上验证。

### 12.3 本机 Windows 真桌面与远控测试（Dry-run 先行，真注入需用户显式同意）

测试目标只用 FixtureApp（扩展多窗口、多文本框、密码框和模拟“发送/删除”按钮）与 Windows 记事本/计算器/专用测试浏览器实例：

1. **虚拟屏采集与 HUD 测试**：强制指定 DXGI / WGC / GDI 各跑 200 帧报告耗时与成功率；模拟 `WDA_EXCLUDEFROMCAPTURE` 失败回退 `hide_during_capture` 并验证 0 泄露与闪烁时间；在 `frames_held` 下验证 0 新截图外发、0 非释放输入。
2. **自身与远控输入识别**：用独立测试进程（非本客户端 nonce）模拟 `SendInput` 鼠标移动/点击/键盘 → 钩子识别为非自身并触发接管；本客户端注入 500 次 → 0 次误判为自己接管或用户。
3. **人机并行（核心反目标验收）**：测试驱动程序模拟用户在记事本持续打字 30 秒，同时 AI 后台任务在另一 PID 的 FixtureApp 用 UIA `set_value`/`invoke` 连续完成 20 步。断言：**记事本里 0 个 AI 字符、系统光标在 UIA 任务期间 0 移动、Fixture 任务成功率 ≥95%，且用户在 Fixture 之外打字期间后台任务正常完成不被误判暂停。**
4. **前台借用冲突互锁测试**：AI 正在前台输入时模拟用户点击/按键——按 §8 定义的互锁矩阵验证：AI 立即停手（p95 ≤25ms）、释放全部按键、至多原子冲突边界内的事件被保护性拦截且下一次用户点击在光标归还后准确落在用户意图位置；测试接管后被打断任务进入 `paused(user_takeover)` 不自动乱跑，其他未执行排队任务按规则调度。
5. **跨进程并发与同进程互斥**：2 个不同 PID 后台 UIA 任务执行区间重叠且结果各自正确；同 PID 两个后台任务交错请求时无一次步骤交叉写入。
6. **按键卡死防护与看门狗测试**：模拟主业务循环假死（挂起 loop 不杀进程）以及模拟 brain 与客户端断联各 20 次：独立看门狗线程（原生线程直接监控共享心跳计数/管道状态，不用 asyncio）在 ≤1.5–2.0s 内释放全部 Agent 持有的键鼠；UIA helper 全部随 Job Object 被清理；强杀整客户端进程（极端 case）验证 UIA helper 因 Job Object 全部退出，并在测试报告中如实说明 Windows 对已被强杀进程所注入按键的 OS 层状态需物理按键恢复（因此设计中组合键单次 down-up 间隔 ≤50ms，拖拽由独立看护计时器限时松手）。

### 12.4 真实模型与语音回放基准（使用用户本地免费端点与本机 SAPI 合成真实声波）

- **模型延迟与通用任务矩阵**：调用 `http://127.0.0.1:18888/v1`（Key 运行时从环境变量或本机 `wb_proxy` 配置自动读取），模型 `kimi-k3.2-flash`（`reasoning_effort="low"`）与 `deepseek-v4.1-flash`（`reasoning_effort="none"`），策略 `single` 与 `race`：多个真实界面截图任务实测 TTFT、首个完整动作行 TTFCL、首动作客户端注入时间、`prompt_cache_hit_tokens`、成功率与 `usage.credit`。
- **语音回放与实时流测试（真实声波，绝不直接文本注入冒充语音测试）**：用本机 SAPI 中文语音合成 ≥20 段不同自然指令声波（16kHz PCM16LE），按真实 40ms 节奏分片发往运行中的 `LocalASR`（`sherpa-onnx` INT8），测首字 partial 延迟、边说边触发 L0/投机的提前量（起音到首个准备动作 vs 说完到动作）、改口语句旧意图残留执行数、非指令语音误触发率、本机 CPU 占用与 RTF。

## 13. 里程碑与交付顺序（v3 聚焦本地免费极速交付）

每阶段完成由 AI 本人跑验收测试并留真实输出；安全/锁不变量未过不进下一阶段。

### M0：环境、工具链、上游基线与本地模型/ASR 探针
- Freefall 分支 `fastlane` @ `855d3ee`；`.gitignore` 加 `.venv/`、`.cache/`。Rust MSVC 1.101.0 与免管理员 SDK 已就绪；Python 3.13.10 `.venv` 已装上游可编辑包与 `sherpa-onnx==2.0.4`（INT8 模型已下载并算 SHA256）。跑上游 Python 与 Rust `--locked` 基线测试。
- 本地模型视觉/思考参数/延迟/前缀缓存预探针已完成（§2.3 实测数据）。

### M1：FastLane 协议 + Python `FastSession` 通道 + Rust `winlive` 感官、极速输入与本地防线
- Python：`fastlane-protocol.v1.json` 与 examples、`protocol.py`、`FastLaneHub`/`FastSession`、独立 `server.py` 与上游 `Hub.websocket` 分流挂钩。
- Rust `winlive`：`proto.rs`（严格 serde 与 schema examples 双向一致）、`sha.rs`（SHA256/HMAC 与黄金向量对齐）、`safety_local.rs`（模式天花板、max 代次 floor、`op_id` 幂等、确认票据、`protected_uia_windows`）、`fast_input.rs`（2ms 极速 SendInput、`EVENT_TAG`、实时取消/接管检查）、`uia_exec.rs`（元素表 `fl_meta`、UIA pattern 执行、密码拒码 `password_manual_only`）、`window_msg` 受限投递、`lease.rs`、`watchdog.rs`（独立线程 1.5s 心跳释放）、`overlay.rs`（不激活预览框）与测试靶窗。
- 验收：schema/hash Python-Rust 对齐；真客户端连真 Python Hub 跑通 Dry-run 抓屏/元素表/预览/取消/lease；外部非 nonce 输入 ≤25ms 停手；断脑 1.5s 看门狗释放按键。

### M2：极速三层核心——本地流式语音（边说边控）+ F8 PTT + 文字 + Flash 行流竞速 + 安全门（首个完整可用版本）
- Python：`SessionView`、`FastGate`、`ConfirmBroker`、`FastTaskBrain`/`FastWireSink`/`run_step_batch`、`route.py`、`locks.py`、`line_rules.py`、`prompts.py`、`planner_http.py`（race/hedge/single）、`asr_local.py`、`ear.py`、`resolver.py`、`instant_zh.py`、`reflex.py`（全部过安全门）、`budget.py`、`coordinator.py`（任务主循环、`submit_user_input`、`revise_task`、说话快照投机预规划、nack 分级）。
- 验收：§12.2 全部离线测试全绿；**真实端到端测试（AI 本人执行）**：Dry-run 全链路；L0 本地反射泛化与延迟测试；真实 `local-relay` Flash 模型在 Fixture/记事本/计算器上完成 **运行时随机参数** 的未见任务并核对应用真实状态；**真实 SAPI 中文声波按 40ms 实时流式发送**验证边说边做（partial 阶段已启动动作）与语音改口旧队列残留为 0；外部非 nonce 注入 ≤25ms 接管停手、密码禁打、Esc Esc 急停。

### M3：多任务多通道并发完全体、长稳与可选 TTS 反馈
- 多任务公平调度、跨 PID 后台 UIA 真并发与超时隔离、受限 `window_msg` 与 `uia` 同进程锁、跨会话确认在本机多连接全链路测试；可选本地 SAPI TTS 播报（播报期暂停送 ASR + 300ms 尾保护防自回声，默认关闭）；`BudgetLedger` 池 credit/并发护栏、30 分钟 soak 泄漏测试。
- 验收：§12.3 人机并行（前台记事本打字 30s 同时另一 PID Fixture 后台 UIA 20 步，0 AI 字符入记事本、光标 0 移动、成功率 ≥95%）、跨进程区间重叠与同 PID 互斥、前台互锁、看门狗假死测试全过。

### M4：远程多 VM Worker 并发与一键打包交付
- 独立 TLS `wss://` worker 监听器（Bearer token 常量时间校验）、worker 端自签证书 SHA256 指纹 pinning、worker 本地 `acting.lock`、多 `DesktopTarget` 并发调度接口（不改上游 `Hub.control` 限制）、跨机确认路由操作者 `app` UI + 执行机 400ms HID 静默证明。有 2 台 VM 测真并行，否则如实标注并用独立多 target 连接验证调度隔离。
- 打包：Rust release `--locked`（`--remap-path-prefix`）与许可文件；Python 目录包；一键启动器（自动检测 `local-relay`、本地读 key 不打印）与 `doctor` 自检命令。

## 14. 留给 Builder 自行决定的事项（已划定边界）

以下实现细节 builder 可直接决定，无需再问人（不得改变本文接口、安全与锁不变量）：

- 模块内私有函数/类命名与文件再拆分粒度；公开协议字段、消息名、URL 路径以 §7 定稿为准，**不得私加字段**（确需修正结构时按 §7 开头协议变更纪律走 schema+测试同步提交）。
- 内部 channel/队列容量、环形缓冲上限微调（只需满足陈旧帧丢弃策略与内存上限不超标）。
- 增量 JSON 解析器的内部索引优化（通过逐字节 fuzz 为前提）。
- UIA helper 每次树遍历的具体属性缓存列表和截断策略（编号元素表遵守上游 `privacy::element_table` 的 150 条上限与排序，`offscreen` 门控表按上游 `gate_table`，不能为了多塞元素破坏上游 `parse_table` 契约；截断时设 `truncated:true` 让模型滚动或 `look_closer`）。UIA helper 单请求预算按 §8.5 固定公式执行，可微调内部单次 COM 查询子超时（≤总预算）。
- 瓦片 diff 采样步长（在光标闪烁不误判、弹窗必检出前提下微调）。
- HUD 颜色、动画曲线、非关键 UI 布局细节（必须 Direct2D/原生自绘轻量窗口，不引入 Electron/WebView2；标注支持中文文本渲染）。
- 配置文件中区间内数值的默认值微调（`still_ms` 在 40–150ms 等本文允许区间），但不得把安全确认默认关闭、把默认 effort 改为 medium/high、或移除密码禁打底线。
- 启动器与构建辅助脚本语言（建议 Python 脚本统一入口，避开 PowerShell 执行策略问题）。

---

## 15. 风险登记与应对（v3）

| 风险 | 概率 / 影响 | 早期信号 | 应对（已内嵌设计） |
|---|---|---|---|
| `wb_proxy` 上游推理 TTFT 波动（实测 0.8–2.9s） | 高 / 高 | TTFCL p95 > 3.5s | `race` 双模型竞速取最快首行；L0 本地反射零模型直达；说话快照投机预规划提前跑；稳定前缀缓存命中降 TTFT |
| Flash 输出散文/自定义标签而非纯动作行 | 中 / 中 | `LineStream` prose 增多 | 固定行格式提示 + 短别名；DeepSeek `none` 零思考与 `race` 兜底；散文/违规立即 fence 结束后续盲执行 |
| `kimi-k3.2-flash` 思考关不全 | 中 / 低 | 响应含少量 `reasoning_content` | 固定 `low`（实测 2–15 token）且 SSE 层丢弃 `reasoning_content`；备选 DeepSeek `none` |
| `race` 池 credit 消耗与上游 429 | 中 / 中 | 429 频率升、`usage.credit` 上升 | 可切 `single`/`hedge`；`BudgetLedger` Semaphore(6) 与 credit 上限、退避重试前核对 epoch/round |
| 远控虚拟屏导致抓屏异常 | 中 / 高 | 抓屏帧超时/失败 | 上游 WGC + GDI BitBlt 兜底；本地看门狗与接管不依赖模型 |
| 模型自点确认或后台通道按确认按钮 | 低 / 高 | 确认窗被 UIA 找到 | `protected_uia_windows` 硬排除；8 键 hash 单次消费票据 + 来源会话校验 + 400ms 前台 HID 静默证明 |
| 密码泄露或确认后重打 | 低 / 极高 | 密码打字命令 | 大脑入队前拒 + 客户端拒打双保险 `password_manual_only`（避开 `secure_field` 前缀） |
| 超时放锁导致并发交错写 | 低 / 高 | 锁区间重叠 | 放锁只认终态+释放确认/lease.closed 或断 WS；客户端原子代次 floor + 原生看门狗兜底 |
| 中文 ASR 误触发/TTS 自激 | 中 / 高 | 非指令触发动作 | 默认 TTS 关闭用屏幕卡片；开 TTS 时播报期暂停送 ASR 防自激；L0 严格模板 + `Resolver` 唯一匹配 |

## 16. 参考资料（v3 实际核对与复用的代码与资产位置）

- 本地运行模型与语音资产（本机实测）：
  - `http://127.0.0.1:18888/v1`：`wb_proxy`（`D:\Tools\workbuddy2api-hub`，`--accounts-dir ...\accounts-readonly`）；其 `_thinking_off_value`（`off/none/disabled/disable`）与 `map_reasoning_effort` 负责 `reasoning_effort` 映射。
  - 本机 `sherpa-onnx==2.0.4` 与 INT8 模型（SHA256 清单在 `.cache/models/asr_models_local.json`）；本机 SAPI `Microsoft Huihui Desktop` 中文语音。
  - 免管理员 NuGet Windows SDK 10.0.22621.3233（`D:\win-sdk`）与 rustup MSVC 1.101.0。
- Freefall @ `855d3ee` Python：
  - `src/freefall/brain/loop.py`：`Brain.__init__`（`config: BrainConfig`、`app_client=True` 走 `gate.finalize`）、`refuses`/`_type_too_long`（`executor.backend.max_type_chars`）、`_plan`（返回 7 键 dict 对应 `assess` kwargs）、`_dispatch`（2253-2669）、`STOPPED_BEFORE_SEND`/`NO_ACKNOWLEDGEMENT`、`_restore_gate`（1934）、`carry_sends`（3704）、`_skip_stopped`（1942）。
  - `src/freefall/safety/gate.py`：`TypedLine`（1808，`self.line` 属性与 `typed_line`/`typed_overflow` property）、`SafetyGate.__init__`（`fallback=LocalDecider()`）、`assess`（3300）、`fast_allow`（3185）、`_checked`（3417）、`finalize`（3615）。
  - `src/freefall/decide/local.py`：`LocalDecider`（406，纯进程内关键词打分零网络）。
  - `src/freefall/server/dispatch.py`：`WireGate`（137，需 `session.cfg` 为 server `Config`、`session.typed_line` 为 `TypedLine`、`s.emit`/`label`）、`as_sent`（512）、`_cmd_serial`（499）、`client_to_session`（612）。
  - `src/freefall/commands.py`：`parse_line`（365，参数 `width/height/index/elements`，无 `space`）、`LineParser`（659，原生跳 `<think>` 与围栏）、`quote`、`ELEMENT_REF_VERBS`。
  - `src/freefall/elements.py`：`ElementStore`、`ElementTable`（`.lines()`/`.get()`）、`parse_table`/`_element`（密码剥文本、中心点在帧内、`unchanged` 匹配规则）。
  - `src/freefall/clock.py`（`SessionClock`、`ActionTiming`）、`src/freefall/act/executor.py`（`Executor`、`ExecResult`）、`src/freefall/capture/ring.py`（`FrameRing.push(frame, seq=...)`）。
- Freefall Rust workspace（`winlive` 直接依赖复用）：
  - `freefall-client-core`：`backend.rs`（`Backends`/`Capture`/`Accessibility`/`Input`/`AxAction`）、`lines.rs`（`parse`/`Line`）、`plan.rs`（`plan`/`plan_unmapped`/`Mapping`/`PlannedEvent`/`scroll_lines`）、`privacy.rs`（`element_table`/`gate_table`/`TargetBinding`/`CapturePlan`/`SECURE_ROLE`）、`safety.rs`（`EVENT_TAG=0x05C7_D1FE`、`UserEvent`）。
  - `freefall-windows`：`win/mod.rs`（`init()`、`backends()`）、`win/capture.rs`（WGC 与涂黑/JPEG）、`win/ax.rs`（`WinAx` 树与 `act` 含 `plan_act` 的 `SetValue(current+text)`）、`uia.rs`（`plan_act`/`role`/`locate`）、`background.rs`（`messages`）、`keys.rs`（`virtual_key`、`EXTRA_INFO`）、`win/monitor.rs`（`Monitor`、`user_input_count()`）、`hooks.rs`。
