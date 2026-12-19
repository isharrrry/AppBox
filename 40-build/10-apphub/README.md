# 40-build/10-apphub · apphub 工程根

本目录是 apphub 的唯一代码与构建工作区：主程序 `src/apphub/`、六个官方插件 `plugins/`、Vue 前端 `web/`、工具 `tools/`、默认配置 `config/` 与示例 `examples/`。

快速命令（在本目录执行，虚拟环境在仓库根）：

```powershell
..\..\.venv\Scripts\python.exe -m pytest -p no:warnings
node tools/build_plugins.mjs
..\..\.venv\Scripts\python.exe tools/typecheck_plugins.py
Push-Location web; npx vitest run; npm run build; Pop-Location
node tools/ui_e2e_check.mjs
..\..\.venv\Scripts\python.exe tools/build_release.py
..\..\.venv\Scripts\python.exe tools/verify_release.py
```

启动：

```powershell
..\..\.venv\Scripts\python.exe -m apphub.host.main                # 默认浏览器网页模式
..\..\.venv\Scripts\python.exe -m apphub.host.main --mode window  # Edge/Chrome 桌面窗口
.\start.bat --desktop
```

文档入口：

- [《README》](../../README.md)
- [《工作区 AGENTS》](AGENTS.md)
- [《Agent 快速上手》](AGENT-QUICKSTART.md)
- [#模块说明与实现约定](docs/modules/)
