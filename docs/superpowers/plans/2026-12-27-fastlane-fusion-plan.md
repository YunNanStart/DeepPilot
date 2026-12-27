# FastLane 实时语音桌面融合 — 实施与验收计划

## 设计依据
以 `docs/superpowers/specs/2026-12-26-freefall-sayhand-realtime-fusion-design.md`（v3）为设计基准，在 Freefall 原仓库代码基础上做增量融合，不改写上游安全门与执行语义。

## 已完成批次
1. **协议与大脑骨架**：FastLane v1 JSON Schema（38 种严格消息）+ 21 字节媒体头 + 42 条哈希黄金向量；`FastLaneHub`/`FastSession`（挂接 `/fastlane/v1/session`，保留 `/v1/session`）；`ConfirmBroker`（400ms 前台 HID 静默票据、跨会话伪造回复拒收）。
2. **执行与安全复用**：`FastGate`（继承 `WireGate`）、`FastTaskBrain`/`FastWireSink`/`run_step_batch`（调用上游 `Brain._plan`/`_dispatch`）；确定性渠道路由矩阵 `route.py`；排序多资源锁 `ResourceLocks`；`BudgetLedger`；`acting.lock` 共享代理锁。
3. **本地模型与流式规划**：`planner_http.py`（OpenAI 兼容 HTTP SSE、Kimi `low` 与 DeepSeek `none` 双模型 `race`/`single`/`hedge`、行语法短别名、流式 `LineParser` 包装、掐流取消）；本地 key 安全解析（不落源码/日志）。
4. **语音与极速路径**：`LocalASR`（sherpa-onnx INT8 + SHA256 清单校验 + 40ms 实时流 partial/final + PTT 快速 flush）；`EarGate` 中文严格口令与 partial 去重；`instant_zh`/`resolver`/`reflex` L0 本地反射；`FastCoordinator` 任务生命周期、L0/L1 切换、句内自我改口重定向、代次/轮次栅栏、接管与 nack 协调。
5. **Rust `freefall-winlive` 原生客户端**：协议与哈希对齐、客户端本地安全准入与票据校验、2ms/字 Unicode `SendInput`（逐字查取消与接管）、多进程合并元素表与逐元素 PID 路由、4 路后台 UIA worker + 2 路 `window_msg` worker、原生确认对话框（默认取消、窗口保护、确认期间前台输入锁定）、点击穿透预览层、1.5s 独立看门狗、F8 PTT、回环控制桥、测试靶窗与 UIA 读回工具。

## 验收批次（由 AI 本人在本机全部实跑）
- [x] 上游 Rust workspace 基线测试与 Python 静态守卫（`test_no_wait_for`）。
- [x] FastLane 离线单测/集成测试（协议、会话与确认安全、任务大脑、SSE 规划器、L0/EarGate、协调器、安全 parity、并发模糊）。
- [x] 基础真机桌面端到端（连续两轮 6/6 通过）。
- [ ] 超复杂多窗口多应用流水线 + 两次中途改口（语音+文本）+ 速度分解与零旧代次执行验证（`run_complex.py` C1）。
- [ ] 真实计算器跨应用计算 + 语音中途改运算数 + UI 结果核对（`run_complex.py` C2）。
- [ ] 后台多 PID 真实重叠与同 PID 串行 + 前台零打扰（`run_complex.py` C3）。
- [ ] 安全专项：外部真实输入接管停手 p95 ≤25ms 且后台不误停、密码拒打无重试、确认允许/取消/票据重放与 400ms 静默实测、Esc-Esc 急停松手与断脑松手。
- [ ] 收尾：启动器/`doctor`/README/许可文件，独立审查并修复 Critical/Important 问题后全量回归，交付完整真实测试报告。
