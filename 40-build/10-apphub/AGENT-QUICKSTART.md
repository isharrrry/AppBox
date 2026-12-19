# Agent 快速上手

给接手 apphub 的 AI 助手的最短路径：

1. 读 [《插件契约》](../../30-design/插件契约.md) 与 [《插件开发与测试调试指南》](../../30-design/插件开发与测试调试指南.md)；
2. 看一个现成示例：`plugins/fixture-demo/`（最小纯 Web 插件）或 `plugins/apphub-notes/`（含 Python + Vue）；
3. 新建插件时，按 `plugins/<id>/{manifest.json,py/,web-src/,web-tests/}` 目录组织，id 只用小写字母/数字/连字符；
4. 壳与插件的硬边界：壳不 import 业务域；插件只 import `apphub.plugin_sdk` / `apphub.application.shared` / 自身模块；跨插件协作用命名服务端口；
5. 构建与测试：
   ```powershell
   node tools/build_plugins.mjs --only <pluginId>
   ..\..\.venv\Scripts\python.exe tools/typecheck_plugins.py
   ..\..\.venv\Scripts\python.exe -m pytest -p no:warnings
   Push-Location web; npx vitest run; Pop-Location
   ```
6. 装到隔离 home 实测：
   ```powershell
   ..\..\.venv\Scripts\python.exe -m apphub --home .tmp\hub init --profile bare
   ..\..\.venv\Scripts\python.exe -m apphub --home .tmp\hub plugin install packages\<id>-<version>.zip --consent
   ..\..\.venv\Scripts\python.exe -m apphub --home .tmp\hub serve --port 5300
   ```
7. 更新对应模块文档（`docs/modules/MOD-xx-*/`）与必要测试；最后给出改动文件、命令结果与未验证项。
