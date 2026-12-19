# AGENTS.md（apphub 工作区）

本文件是 `40-build/10-apphub/` 代码区的工作契约；仓库级入口见 [《根 AGENTS》](../../AGENTS.md)。

## 1. 先读什么

- 架构与边界：[《架构与插件理念》](../../30-design/架构与插件理念.md)
- 字段级契约：[《插件契约》](../../30-design/插件契约.md)
- 开发与调试：[《插件开发与测试调试指南》](../../30-design/插件开发与测试调试指南.md)
- 新对话提示词：[《Agent 开发插件提示词》](../../30-design/Agent开发插件提示词.md)
- HTTP 接口：[《API契约》](../../30-design/API契约.md)
- 模块说明与实现约定：`docs/modules/`

## 2. 工作约定

- Windows 使用 PowerShell，不用 bash/WSL；后端 Python 用仓库根 `.venv`（本目录下执行 `..\..\.venv\Scripts\python.exe`）。
- 测试隔离在 `tmp_path` 或 `.tmp`，不读写真实 `config/services.local.yaml`、`config/console-settings.json`、`config/credentials.json` 与运行数据。
- 不把真实令牌、密码、客户项目名、内网地址、个人路径写进代码、测试或文档；示例用 `127.0.0.1`、`192.0.2.x`、`example.invalid`。
- 壳（`src/apphub/`）不得 import 六个业务域；插件只允许 import `apphub.plugin_sdk`、`apphub.application.shared` 与自身模块。
- 新增壳源码文件必须同步登记到 `src/apphub/host/tests/test_architecture.py` 的 `SHELL_PROTECTED_FILES`。
- 插件构建后不提交 `plugins/*/web/`、`packages/`、`data/`、`logs/`、`web/node_modules/`、`src/apphub/web/dist/`。

## 3. 常用命令

```powershell
cd 40-build\10-apphub
..\..\.venv\Scripts\python.exe -m pytest -p no:warnings
node tools/build_plugins.mjs
..\..\.venv\Scripts\python.exe tools/typecheck_plugins.py
Push-Location web; npx vitest run; npm run build; Pop-Location
node tools/ui_e2e_check.mjs
..\..\.venv\Scripts\python.exe tools/build_release.py
..\..\.venv\Scripts\python.exe tools/verify_release.py
```

## 4. 启动与 CLI

- 默认浏览器模式：`apphub serve` 或 `..\..\.venv\Scripts\python.exe -m apphub.host.main`；
- 桌面窗口模式：`apphub serve --mode window` / `--desktop`（或 `start.bat --mode window`）；
- 安装插件：`apphub --home <dir> plugin install <zip> [--consent]`；
- 运行 home 默认源码树为 `40-build/10-apphub/`，pip 安装后为 `APPHUB_HOME` 或平台用户数据目录。
