<p align="center">
  <img src="assets/deeppilot-banner.svg" alt="DeepPilot — 借用 DeepSeek 模型能力，开口说话即操控电脑" width="100%">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT">
  <img src="https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6?logo=windows" alt="Windows 10/11">
  <img src="https://img.shields.io/badge/Model-DeepSeek%20%7C%20Kimi%20%7C%20多模型-1E88E5" alt="Models">
  <img src="https://img.shields.io/badge/Python-3.11%2B-blue" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/ASR-本地离线%20sherpa--onnx-orange" alt="Offline ASR">
</p>

# DeepPilot 声航 · 开源智能语音桌面操控助手

**一句话概括：DeepPilot 是一个完全开源的 Windows 语音操控助手，最核心的特点就是可以直接“借用” DeepSeek 等模型的能力——你对着电脑开口说话，它就能帮你点鼠标、敲键盘、填输入框、画框标注、实时检测屏幕，并把回答和结果用透明字幕显示在屏幕上。**

不依赖 OpenAI 官方 API，不需要昂贵的 GPT Key：只要接入任意兼容 OpenAI 接口的模型服务（DeepSeek 官方开放平台、本地或局域网内的 OpenAI 兼容中转网关等），就能直接驱动整套语音操控流程。

---

## 一、核心亮点：自由“借用” DeepSeek 模型

- **直接接入 DeepSeek 模型驱动**：支持 DeepSeek 系列模型（如 `deepseek-chat`、`deepseek-reasoner` 或本地中转上的 `deepseek-v4.1-flash` 等）作为规划模型或协同模型。
- **双模型竞速 / 单模型极速自由选**：
  - `single`（单模型极速）：指定一个模型（如 DeepSeek 或 Kimi）单独快速出指令，延迟稳定；
  - `race`（多模型竞速）：DeepSeek 与 Kimi 等多路模型同时规划、谁先出可用指令用谁，互相兜底不掉链子；
  - `hedge`（对冲）：主模型响应超过设定阈值时自动启动备用模型接管。
- **兼容标准 OpenAI 协议**：只要服务暴露 `/v1/chat/completions` 且支持视觉图片输入（用于看屏幕），即可通过 `planner_base_url` 与 `FASTLANE_MODEL_API_KEY` 接入；模型名、接口地址、推理强度均可自定义。
- **密钥安全**：API Key 从环境变量 `FASTLANE_MODEL_API_KEY` 或本地配置文件读取，**绝不打印到日志、不写死进代码**。

---

## 二、功能特性一览

### 1. 极速语音操控 · 边说边做
- **本地离线中文语音识别**：采用 `sherpa-onnx` INT8 流式模型（中英双语），**声音数据完全不出本机**。
- **免提说话 + 按键说话双模式**：默认免提，直接开口说话即可执行；环境嘈杂时可按住 **F8** 说话，松开立即识别执行。
- **毫秒级本地指令（L0）**：`打开记事本`、`往下滚两格`、`撤销`、`保存` 等高频操作在说话中途 partial 阶段即触发，无需等大模型思考完。
- **连续多轮、随口改口**：支持多子句连续执行（“打开记事本然后输入你好”）、跨任务上下文记忆；说“不对，改成…”或“算了，换成…”自动停掉旧任务按新意图继续，不会把口误当成纯取消。
- **连续听音与尾音保护**：自然停顿不断句、轻声尾音不吞字；你一开口说新话，上一句未结束的回复立即停下不插嘴。

### 2. 精准屏幕标注与修改（第一核心）
- **主动精准标注**：喊“用绿色框出保存”、“圈出确定”、“箭头指向 XX”，位置紧贴控件零偏移；窗口移动时标注**自动跟随控件移动**。
- **原地修改标注（不叠框、不影响其它标注）**：
  - `把刚才那个框改成蓝色`（支持红/蓝/绿/橙/黄/紫/粉/黑）
  - `把刚才的字改成 …`（原地改标注文字）
  - `把框放大一点` / `把圈缩小一点`（中心不变缩放）
  - `擦掉刚才那个标注`（只删最后一个，其它保留）
  - `清除标注`（一键清空）
- **智能定位标注（控件 + 视觉双通道）**：
  - 说 `帮我标注一下输入框在哪里`：本地按**控件角色**毫秒找到输入框并框出，字幕告诉你方位，绝不弹“没有找到目标”。
  - 说 `帮我标注一下孙悟空在哪里` 或画面里的非控件图案：本地控件表找不到时，自动调用**多模态视觉模型看屏幕截图**定位并画框标出，字幕说明位置。

### 3. 实时检测（三种模式）
- **鼠标悬停实时检测**：说 `开启实时检测` 指针指哪高亮哪，`关闭实时检测` 关闭。
- **关键词目标实时锁定**：说 `实时检测保存` 或 `盯着下载按钮`，本地持续盯 UIA 控件流，目标一出现就锁住跟随，消失自动撤框。
- **屏幕变化实时框选**：说 `实时检测屏幕变化`，屏幕哪里刚弹出变化（新消息、弹窗、进度完成）就实时用橙框圈出来。
- **鼠标处即查**：说 `检测鼠标这里是什么` 立刻标出指针下方最顶层可操作控件；说 `停止检测` 一键停掉所有检测且不动你的其它标注。

### 4. 绘画速写与清爽界面
- **模型简笔速写 + 真实画图**：支持让模型流式生成平滑折线在屏幕上速写简笔画（小猫、小狗、图形等），也支持调用系统“画图（mspaint）”程序用真实鼠标平滑画线。
- **轻量视觉交互**：圆润指针、顶部简洁状态条 + 真实麦克风电平波形、**屏幕下方透明底白描边字幕**（回答与执行结果清晰可读，约 10 秒自动消失；说 `清除字幕` 立即清除）。
- **克制且严格的安全确认**：日常点击、移动、普通标注不弹窗打扰；只有涉及发送、支付、高危修改等敏感操作时才出现 **5 秒倒计时圆环**（`Enter` 允许 / `Esc` 取消 / 超时自动取消）。

---

## 三、快速开始（Windows 10 / 11）

### 1. 准备环境
- Python **3.11+**（推荐 3.11 / 3.12 / 3.13）
- Rust 工具链（`cargo`，用于编译原生 Windows 客户端）
- 克隆本仓库并创建 Python 虚拟环境：

```powershell
git clone https://github.com/YunNanStart/DeepPilot.git
cd DeepPilot
python -m venv .venv
.venv\Scripts\python.exe -m pip install -U pip
.venv\Scripts\python.exe -m pip install -e .
.venv\Scripts\python.exe -m pip install sherpa-onnx httpx pillow python-dotenv
```

### 2. 准备本地离线语音模型（ASR）
下载官方中英双语流式识别模型 `sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20`：
- 官方 Release 压缩包：`https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20.tar.bz2`
- 解压到 `.cache/models/` 目录下，然后运行项目自带的清单生成脚本（自动生成大小与 SHA256 校验清单）：

```powershell
.venv\Scripts\python.exe scripts\setup_asr_model.py --dir ".cache\models\sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"
```

### 3. 配置借用 DeepSeek（或其他模型）接口
模型接入通过 `FastLaneConfig` 配置。编辑 `scripts/run_voice_live.py` 中的 `FastLaneConfig(...)`（或直接修改 `src/freefall/fastlane/config.py` 默认值）：

- **方式 A：使用 DeepSeek 官方开放平台 API**
  - 将 `planner_base_url` 设为 `"https://api.deepseek.com/v1"`，`planner_model_primary` 设为 `"deepseek-chat"`（或你想要的 DeepSeek 模型名）；
  - 设置环境变量传入你的 DeepSeek API Key（不要在代码里明文写 Key）：
    ```powershell
    $env:FASTLANE_MODEL_API_KEY = "你的 DeepSeek API Key"
    ```
- **方式 B：使用本地 / 局域网 OpenAI 兼容中转网关**
  - 项目默认连接 `http://127.0.0.1:18888/v1`（本地中转服务），默认主模型 `kimi-k3.2-flash`、协同/备选模型 `deepseek-v4.1-flash`；
  - 想让 **DeepSeek 当主力模型**：把 `planner_model_primary` 改为中转支持的 DeepSeek 模型名（如 `deepseek-v4.1-flash`），需要双模型竞速时将 `planner_strategy` 设为 `race` 即可同时调用 DeepSeek 与 Kimi 抢答。

> 提示：用于看屏幕做视觉定位的模型需要支持图像输入；纯文本对话接口与视觉接口都在同一个 `planner_base_url` 下工作。

### 4. 编译原生 Windows 客户端
```powershell
scripts\fastlane-cargo.cmd build --release --locked -p freefall-winlive --bins
```
编译产物默认输出到 `D:\ft-target\release\`（或仓库 `target/release/`）。

### 5. 启动使用
双击运行 **`scripts/start_voice_live.cmd`**，或在终端执行：
```powershell
.venv\Scripts\python.exe -X utf8 scripts\run_voice_live.py
```
启动后看到屏幕顶部出现语音状态胶囊、终端提示麦克风已开始采集，就可以**直接开口说话**了。

---

## 四、常用口令速查表

| 类别 | 你可以直接说的话 |
| --- | --- |
| 基础操控 | `打开记事本`、`打开浏览器搜索…`、`点击保存按钮`、`往下滚三格`、`切换窗口`、`最小化窗口` |
| 输入与修订 | `在输入框里输入……`、`在城市输入框里输入北京`、`把城市输入框改成上海`、（先说 `输入` 停顿后说正文，也会自动补入） |
| 快捷键 | `撤销`、`重做`、`保存`、`复制`、`粘贴`、`全选`、`回车` |
| 改口与停止 | `不对，改成……`、`算了，换成……`（改口继续执行）、`取消` / `算了`（立即停止任务） |
| 屏幕标注 | `用绿色框出保存`、`高亮确定`、`箭头指向输入框`、`把刚才那个框改成红色`、`擦掉刚才那个标注`、`清除标注` |
| 智能定位 | `帮我标注一下输入框在哪里`、`帮我标注一下画面里的某某`、`某某在哪里` |
| 实时检测 | `开启实时检测`、`实时检测某某按钮`、`实时检测屏幕变化`、`检测鼠标这里是什么`、`停止检测`、`关闭实时检测` |
| 对话问答 | `你可以干什么`、`给我讲个冷知识`、任何想对它说的话（会在屏幕下方字幕回答） |
| 画画速写 | `画个小猫`、`画个爱心`（在画图程序里也可直接用真实鼠标画） |

**紧急停止**：任何时候连按两下 **`Esc`** 或接管鼠标键盘，立即交还控制权。

---

## 五、项目结构简介

```text
src/freefall/fastlane/        # 核心 Python 语音与决策引擎
  asr_local.py                # 本地 sherpa-onnx INT8 流式 ASR
  coordinator.py              # 连续流式会话、多子句、改口与任务调度
  instant_zh.py / reflex.py   # 本地毫秒级 L0 指令模板与反射执行
  planner_http.py             # OpenAI 兼容多模型规划（DeepSeek / Kimi 等，single / race / hedge）
  annotate.rs (Rust 侧)       # 见 clients/winlive
  ink_commands.py             # 本地口语标注、标注原地修改、速写接入
  annot_memory.py             # 标注 tag 记忆（原地替换/局部删除保留跟随）
  visual_locate.py            # 控件角色定位 + 多模态视觉定位标注
  realtime_detect.py          # 关键词目标实时跟踪、屏幕变化检测
  subtitle.py / client.rs     # 底部透明字幕与状态交互
clients/winlive/              # Rust 原生 Windows 客户端（低延迟鼠标键盘、UIA、覆盖层渲染、安全门）
scripts/                      # 启动脚本、模型清单生成工具、E2E 测试脚本
tests/fastlane/               # 回归与单元测试
```

---

## 六、开源协议与隐私说明

- **开源协议**：本项目采用 **MIT License** 开源，任何人都可以自由使用、修改、分发（详见根目录 `LICENSE` 文件）。
- **隐私**：语音识别模型完全在本机运行，原始麦克风音频不会上传到任何云端；发往你所配置的模型接口的仅是任务截图、界面元素摘要和你的文字指令。
