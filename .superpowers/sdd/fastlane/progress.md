# FastLane Fusion — 进度账本与关键裁决（SDD Ledger）

## 基线与设计源
- 原始基线提交：`855d3ee`（用户提供的 Freefall 代码，另参考 sayhand 速度理念设计 v3 文档 `docs/superpowers/specs/2026-12-26-freefall-sayhand-realtime-fusion-design.md`）。
- 分支：`fastlane`（只本地 commit，不 push 外部）。关键里程碑提交：`731aa1f` → `e54b8f4` → `dfaf69c` → `6659c11`。
- 模型约束：只用本机 `http://127.0.0.1:18888/v1` 上的 `kimi-k3.2-flash` (`reasoning_effort=low`) 与 `deepseek-v4.1-flash` (`reasoning_effort=none`)；key 从环境变量或本机 `wb_proxy` 配置自动读内存，绝不落盘明文或日志。
- 语音约束：本机 `sherpa-onnx` INT8 中英双语流式识别（音频不出本机，SHA256 清单强校验），真实声波 PCM `kind=2` 流测试，不用文本冒充语音输入 ASR。

## 关键裁决（Rulings）
1. **主帧不二次缩放**：原 `_encode_jpeg_b64(max_edge=1024)` 把 1440/2160 屏幕图缩到 1024，导致模型像素坐标与元素表/客户端 Mapping 不一致；改为原帧 JPEG 直发，三方统一在 frame pixels 空间，并在提示词写明真实帧宽高。
2. **多窗口合并元素表 + 逐元素 PID 路由**：`winlive` 原先只给前台 PID 出表，跨应用任务必须来回切前台。现同时采集最多 5 个可见非保护 PID 的 UIA 树合并成一张表（≤150 行统一编号），`fl_meta.el_proc` 映射每个元素 `n` 的真实 `pid`；`CachedTable.el_pid` 记录 `n -> (pid, pid_start)`，`execute_element_command` 按该元素自身 PID 重新读树并严格校验身份。`planner_http` 给每行附 `[pid=...]` 供模型区分同名控件。
3. **元素表稳定 ID 与 `unchanged` 复用**：内容签名不变时复用原 `table_id` 推 `unchanged: true`（必须带 schema 必填的 `elements: []`），显式 `ax.query` 总回全量；`SharedTableCache` 扩到 64，防止模型引用的表被挤出。
4. **前台元素指令物理点击语义**：UIA `SetFocus` 在非前台窗口不激活窗口导致裸打字落空；前台 `press #N`/`type #N` 改为用 `Mapping` 计算元素中心后做带 `EVENT_TAG` 的真实 `SendInput` 点击，点击前核验 `WindowFromPoint` 归属目标 `pid` 与 `start_time`（被遮挡拒绝 `off_target_window`），`type #N` 点击后再做密码焦点复核 + 2ms Unicode 快打。后台 `uia` 通道保持严格 `WinAx::new(true)` 不抢焦点。
5. **UIA 客户端冷启动初始化竞态**：多线程同时首次 `CreateCacheRequest` 会偶发 `0x80004005`，加主线程预热与 `UiaEngine::new` 重试退避解决。
6. **改口语义与 L0 状态机修复**：
   - 显式改口（`is_revise_text`）替换 `user_text`（经 `clean_revise_instruction` 去句首“不对”），清空 `extra_text_inputs`，已完成步骤通过 `commit_log` 回执摘要传给模型，绝不双重拼接；补充指令（“补充一下”）才追加 `extra_text_inputs`。
   - L0 也要拿 `acting.lock`（与 L1 一致防外部 Freefall 冲突），拿不到锁不弹 `l0_queue`、不误标 `done`；L0 执行期间 epoch 变化不标 done。
   - `_record_event` 首参改名 `event_type`，修复与调用处 `kind=` 字段冲突导致的 TypeError。
   - 取消任务后裸说“继续”不恢复也不新建任务；暂停可恢复任务说“继续”恢复原任务；`waiting_user` 唯一任务合并用户回答（如“13寸”）。
   - 语音 partial 只在句首第一个碎字试一次 L0 是错的：规则 5 对新 partial 只建 `provisional_shell_uid` 投机壳并走防抖（`speculative_quiet_ms=220ms`），不立即起 L1 模型；规则 2 对每个增长 partial/final 重试 L0，命中后用 `_promote_to_l0` 原子 bump epoch + 发 `computer.input.cancel` 栅栏 + 中止在飞 L1 并切 L0；`l0_committed_uid` 防同一句话尾音导致二次点击；句内自我改口（壳任务未提交步骤时含“不对/改成”）重定向改口到前序真实活动任务。
   - `type_text` 在任何来源的 partial 阶段一律挂起（含 PTT partial），仅 final 触发。
7. **跨进程 Win32 `GetWindowText` 坑**：跨进程读 Edit 走标题缓存不可靠，E2E 测试读回与复位统一用原生 UIA `ValuePattern`（`examples/field_tool.exe`），与 fixture 内部回调打印双重核对。
8. **安全底线**：
   - `SafetyGate`/`WireGate` 原样继承，`FastGate` 只改 `ask` 走 `ConfirmBroker`；parity 测试与上游裁决完全一致。
   - 客户端 `SafetyLocal`：模式天花板、`max` 代次 floor 收敛（旧 cancel 不能拉低 floor）、`op_id` 幂等缓存、票据单次消费（失败也消费）+ 8 键哈希 + 400ms 前台 HID 静默窗口（仅前台 SendInput 计，UIA 后台不计）。
   - 确认窗原生弹出，默认焦点“取消”，HWND/PID 保护名单 + `ui_input_hold` 阻止弹卡期间未确认前台输入；模型/客户端不可自动化本进程窗口。
   - 密码角色字段在 `route.py` 与客户端双层拒打并统一 `password_manual_only` 前缀（绝不发上游 `secure_field` 触发确认后重输路径）。
   - 模型/客户端禁止绕过 `SafetyGate`；遮挡拒绝点击保护真实安全。

## 已通过的测试基线
- Python `tests/fastlane/` + `tests/test_no_wait_for.py`：42 项全过（另加 `ax.elements unchanged` schema 回归测试通过）。
- Rust `freefall-winlive --locked`：全过；Rust 全 workspace `--locked` 除 3 条全码点穷举慢测试外全过（`WS_FAST_EXIT=0`）。
- 真机桌面简单基线连续两轮 6/6 全过（见 `test_evidence/desktop_1798335047` 与 `desktop_1798335070`）：L0 点击 52.5/55.0ms、L1 随机串 1.62/1.74s、改口后字段精确等于新 token 0 残留。

## 当前进行中（用户最新目标）
用户要求：**以超复杂场景 + 中途频繁改变 + 监测速度为目标，不以简单任务为目标**。
- 正在跑 `scripts/e2e/run_complex.py`（C1 多窗口两次中途改口+语音插话+测速+零旧代次执行；C2 真实计算器跨应用计算+语音改运算数；C3 后台多 PID 锁下跨 PID 重叠与同 PID 串行+模型驱动后台任务不抢前台）。
- 语音首轮真声波测试暴露了 SAPI 机器音在部分词上导致流式 zipformer 叠字（如“记记”“改改”），已通过离线预检挑选发音干净的自然句式作为 TTS 输入（ASR 本身仍 100% 处理真实声波），并已把 partial 建任务与句内改口重定向修好。
