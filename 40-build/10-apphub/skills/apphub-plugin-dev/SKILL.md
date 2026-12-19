---
name: apphub-plugin-dev
description: 在 apphub 仓库中按插件契约开发、构建、安装与测试一个新插件。
---

# apphub 插件开发 Skill

## 触发场景

用户要求在 apphub 中新建或扩展插件时使用。

## 必读

1. `30-design/插件契约.md`（字段级唯一契约）
2. `30-design/插件开发与测试调试指南.md`
3. `40-build/10-apphub/AGENTS.md`

## 硬约束

- 插件目录：`plugins/<id>/`，id 匹配 `^[a-z][a-z0-9]*(-[a-z0-9]+)*$`；
- Python 只 import `apphub.plugin_sdk` / `apphub.application.shared` / 自身模块；
- 前端只 import 相对模块、`vue`、`element-plus`、`@apphub/sdk`、`@shared/*`；
- 跨插件协作用命名服务端口，不读对方数据表；
- 第三方插件必须通过摘要确认；测试不联网、不启动真实业务进程。

## 流程

1. 说明需求理解、插件 id、贡献项（nav/routes/settingsTabs/slots/capabilities）与数据/接口；
2. 建目录与 manifest，实现 Python `register(ctx)` / 前端入口；
3. 写后端/前端测试；
4. 构建、类型检查、测试：
   `node tools/build_plugins.mjs --only <id>`；`pytest`；`vitest`；
5. 用 `apphub --home .tmp/hub plugin install packages/<id>-<version>.zip --consent` 隔离安装验证；
6. 更新模块文档并汇报真实测试结果。
