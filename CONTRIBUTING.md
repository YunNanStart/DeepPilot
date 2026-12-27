# 参与贡献

感谢关注 DeepPilot！欢迎通过 Issues 提交功能建议、问题反馈，或直接提交 Pull Request 改进代码。

## 提交代码
1. 从 `main` 分支拉出自己的开发分支。
2. 保持代码风格与现有模块一致；修改语音/标注核心逻辑后请运行回归测试：
   ```powershell
   .venv\Scripts\python.exe scripts\pt.py tests/fastlane/ --timeout-s 600
   ```
3. 提交 Pull Request 时请简要说明改动动机、实现方式和测试结果。

## 安全与隐私约定
- 请勿在代码中硬编码任何 API Key、Token 或个人隐私路径；密钥统一使用环境变量（如 `FASTLANE_MODEL_API_KEY`）。
- 本地离线语音模型与截图缓存属于本地运行产物，不要提交进仓库。
