# AGENTS.md（仓库入口）

面向所有 AI 助手（Codex / Claude Code / 其他）的入口文件。真正的工作区在 `40-build/10-apphub/`，完整行为契约见 [《40-build/10-apphub/AGENTS.md》](40-build/10-apphub/AGENTS.md)。

动手前先读：

| 想了解 | 文档 |
| --- | --- |
| 项目定位、命令、目录 | [《README》](README.md) |
| 架构总览与术语表 | [《架构总览》](30-design/架构总览.md) |
| 架构与插件边界 | [《架构与插件理念》](30-design/架构与插件理念.md) |
| 插件字段级契约 | [《插件契约》](30-design/插件契约.md) |
| 插件开发/构建/调试 | [《插件开发与测试调试指南》](30-design/插件开发与测试调试指南.md) |
| 给新对话 AI 的一句话提示词 | [《Agent 开发插件提示词》](30-design/Agent开发插件提示词.md) |
| 模块说明与实现约定 | `40-build/10-apphub/docs/modules/` |
| 测试与验收 | [《50-verify》](50-verify/README.md) |
| 发布与现场部署 | [《60-deliver》](60-deliver/README.md) |
| 写作与文档规范 | [《写作规范》](00-admin/写作规范.md) |

快速规则：

- 不把真实令牌、密码、客户项目名、内网地址、个人目录写进代码与文档。
- 壳不 import 六个业务域；插件只走 `apphub.plugin_sdk` / Web `ctx` / 命名服务端口。
- 测试用 `tmp_path` / `.tmp` 隔离；Windows 用 PowerShell，不用 bash/WSL。
- 改完文档跑相对链接检查。
