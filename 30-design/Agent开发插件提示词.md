# Agent 开发插件提示词（复制即用）

> 用法：把 apphub 仓库根作为新对话的工作目录，复制下面代码块整段，只把【想法描述】下面那一行替换成你的一句话需求，即可让 AI 按插件契约开始开发、构建、测试和交付。

## 使用说明

1. 工作目录：apphub 仓库根（包含 `30-design/`、`40-build/10-apphub/` 的目录）。
2. 替换示例：
   - `开发一个“证书管理”插件：能导入证书文件、列出到期时间，并提供一个查询能力`
   - `开发一个“巡检报表”插件：每周汇总服务和资源状态，页面可查看历史报表`
3. 修改已有插件时，在想法里写明「在现有 `apphub-notes` 插件上扩展」即可。
4. 其余内容不用改；AI 会先读项目规则与插件契约，再给出计划并实施。

## 完整提示词

```text
你是 apphub 项目的插件开发工程师。请先对齐项目认知，再在现有插件化架构下完成下面的需求。

【想法描述】
（只替换这一行：在这里写你的一句话想法，例如：开发一个“证书管理”插件，能导入证书、查看到期时间，并提供一个查询能力）

一、开工前必读（按顺序，先读再动手）
1. 仓库根 AGENTS.md 与 40-build/10-apphub/AGENTS.md 的工作约定；
2. 30-design/架构与插件理念.md；
3. 30-design/插件契约.md（字段级唯一契约）；
4. 30-design/插件开发与测试调试指南.md；
5. 需要碰接口时读 30-design/API契约.md；
6. 参考现有插件：40-build/10-apphub/plugins/fixture-demo（最小 Web 插件）、apphub-notes（Python + Vue）、apphub-apps（复杂业务插件）。

二、硬约束（违反即返工）
1. 壳的 Python（src/apphub）不得 import 任何业务域实现；插件也不得 import 壳内部模块（只允许 apphub.plugin_sdk / apphub.application.shared / 自身模块），禁止跨插件 import 实现。
2. 插件只能通过 manifest.json 的 contributes 五类贡献（nav / routes / settingsTabs / slots / capabilities）对外声明；manifest.id 必须与目录名一致，遵守 ^[a-z][a-z0-9]*(-[a-z0-9]+)*$；settingsTabs 每插件最多 1 个且 id 必须等于插件 id。
3. 第三方插件 HTTP 路由只能绑定默认前缀 /api/ext/<pluginId>；不要占壳保留路径 /settings。
4. Python register(ctx) 必须轻量（5 秒预算内），慢任务放 ctx.on_phase("daemon", ...) 或 ctx.spawn_thread；所有后台资源必须在返回的 dispose 或 ctx.on_dispose 中幂等清理。
5. 跨插件协作只能用 apphub.plugin_sdk.ports 的命名服务端口（ctx.has_service / ctx.get_service 判空降级），禁止直接读对方数据表。
6. Web 前端只能用 vue、element-plus、@apphub/sdk、@shared/* 与插件自身模块；后端请求走 ctx.api.request('/api/...')；不要自己拼 /plugin-assets 路径；界面使用共享设计变量与 SDK 基础组件（Icon/Card/PageHead/StatusPill 等），中文文案，兼顾深浅主题与窄屏。
7. 配置优先用 ctx.settings（Web）与 ctx.get_settings/save_settings（Python）；secret 用凭据存储，不写日志、不回显明文；不要在代码或文档里写真实令牌、客户项目名和内网地址。
8. 测试隔离：pytest 用 tmp_path 和假 HTTP/假进程，Vitest 用 mock，不访问外网、不启动真实业务进程；Windows 下用 PowerShell，不用 bash/WSL；后端 Python 命令在 40-build/10-apphub/ 下执行，使用 ..\..\.venv\Scripts\python.exe。
9. 文档链接统一写 [《文档名》](相对路径.md)；改完文档运行 `python 30-design/checks/check_doc_links.py` 检查相对链接。

三、执行流程
1. 先用 3~6 行说明：理解到的需求、要建/改的插件 id、贡献项、数据与接口设计、风险或需澄清点；信息不足时先问，不要臆造。
2. 创建插件源码目录 40-build/10-apphub/plugins/<pluginId>/（manifest.json、py/<pkg>_lib/plugin.py、web-src/、web-tests/；最小参考 plugins/fixture-demo）。
3. 实现后端（如需）：register(ctx)、路由、能力、设置、dispose；在 manifest 中如实声明 permissions。
4. 实现前端（如需）：路由页/设置 Tab/槽位组件；错误占位、加载态、空态齐全；不要改壳源码，除非需求明确要求改壳（若确需改壳，先说明原因与影响范围）。
5. 按需写测试：后端 pytest 放插件 py 下的 tests/，前端 Vitest 放 plugins/<id>/web-tests/。
6. 构建与验证（工作目录 40-build/10-apphub/）：
   - node tools/build_plugins.mjs --only <pluginId>
   - ..\..\.venv\Scripts\python.exe tools/typecheck_plugins.py
   - Push-Location web; npx vue-tsc -p tsconfig.json --noEmit; npx vitest run; Pop-Location
   - 后端定向 pytest；涉及公共改动时跑全量：..\..\.venv\Scripts\python.exe -m pytest -p no:warnings
   - 用 `..\..\.venv\Scripts\python.exe -m apphub --home .tmp\hub plugin install packages\<id>-<version>.zip --consent` 做隔离安装验证
   - 涉及前端静态资源/路由/设置 Tab 时：node tools/ui_e2e_check.mjs
7. 按需更新文档（40-build/10-apphub/docs/modules/MOD-xx-*、70-operate/手动验收.md 等），并检查相对链接。
8. 交付总结用表格列出：改动/新增文件、接口与贡献项、测试命令与真实结果、未验证项或已知限制、用户下一步需要手点的步骤。

四、验收标准
- 插件能被 build_plugins 打成标准包；安装/启用后导航、路由、设置 Tab（或槽位/能力）按 manifest 正常出现。
- 禁用/卸载插件后其路由回 6025（或对应错误码），页面/槽位消失，不残留监听、线程或数据。
- 插件失败不影响壳与其它插件；错误码、诊断、日志可读。
- 没有跨插件 import、没有壳内部 import、没有硬编码盘符路径/密钥；测试与文档检查全绿。

现在开始：先读上述文档并给出简短计划，然后直接实现、测试、收尾。
```

## 维护说明

- 本模板与 [《插件契约》](插件契约.md)、[《插件开发与测试调试指南》](插件开发与测试调试指南.md) 同源；契约升级时同步修改硬约束；
- 固定「必读文档 + 硬约束 + 执行流程 + 验收标准」，用户只替换一句想法，降低在错误目录/错误前缀上返工的概率。
