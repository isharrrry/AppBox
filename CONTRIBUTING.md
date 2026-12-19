# 参与贡献

## 先读什么

| 想了解 | 先读 |
| --- | --- |
| 项目定位与命令 | [《README》](README.md) |
| 架构总览与术语表 | [《架构总览》](30-design/架构总览.md) |
| 架构与插件边界 | [《架构与插件理念》](30-design/架构与插件理念.md) |
| 插件字段契约 | [《插件契约》](30-design/插件契约.md) |
| 从零开发/调试插件 | [《插件开发与测试调试指南》](30-design/插件开发与测试调试指南.md) |
| HTTP 接口 | [《API契约》](30-design/API契约.md) |
| 测试与验收 | [《测试与质量约束》](50-verify/测试与质量约束.md)、[《验收报告》](50-verify/验收报告.md) |
| 发布与 pip 安装 | [《发布与安装》](60-deliver/发布与安装.md) |
| 写作与文档规范 | [《写作规范》](00-admin/写作规范.md) |

## 开发约定

- 所有代码在 `40-build/10-apphub/`；顶层编号目录是唯一的文档/交付分类方式。
- Windows 使用 PowerShell；后端 Python 命令优先用仓库根 `.venv`：
  `..\..\.venv\Scripts\python.exe`（工作目录 `40-build/10-apphub`）。
- 测试隔离在 `tmp_path` 或 `.tmp`，不要读写真实 `config/` 与运行数据。
- 插件必须遵守 [《插件契约》](30-design/插件契约.md)：壳不 import 业务域，插件只通过 `apphub.plugin_sdk` / Web `ctx` / 命名服务端口交互。
- 不提交真实令牌、密码、客户项目名、内网 IP、机器名或个人目录。

## 提交前自检

```powershell
cd 40-build\10-apphub
..\..\.venv\Scripts\python.exe -m pytest -p no:warnings
node tools/build_plugins.mjs
..\..\.venv\Scripts\python.exe tools/typecheck_plugins.py
Push-Location web; npx vitest run; npm run build; Pop-Location
node tools/ui_e2e_check.mjs
..\..\.venv\Scripts\python.exe ..\..\30-design\checks\check_doc_links.py
```

发布 wheel 前另跑：

```powershell
..\..\.venv\Scripts\python.exe tools/build_release.py
..\..\.venv\Scripts\python.exe tools/verify_release.py
```

详细发布步骤见 [《发布与安装》](60-deliver/发布与安装.md)，变更记录约定见 [《00-admin》](00-admin/README.md)。
