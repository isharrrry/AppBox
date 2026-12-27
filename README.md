# apphub · 通用插件化应用与服务编排控制台

> 仓库：[Gitee](https://gitee.com/the50w/appbox) · [GitHub](https://github.com/isharrrry/apphub) ｜ 发行包：[Releases](https://github.com/isharrrry/apphub/releases)

![CI](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Node](https://img.shields.io/badge/Node-22-339933?logo=node.js&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)
![pip](https://img.shields.io/badge/pip-apphub--core-3776AB?logo=pypi&logoColor=white)

apphub 是一个运行在本机的轻量控制台：把「条目 + 启动方式」管起来，完成进程启停、端口归属查看、看门狗值守、应用与仓库管理、笔记、资源采集与上报。它**只操作本机进程**，不参与具体业务系统的合同接口；业务能力通过标准插件包按需安装、启停和替换。

## 核心特性

| 能力 | 说明 |
| --- | --- |
| 通用壳 + 官方插件 | 壳只保留鉴权、统一信封、插件生命周期、槽位路由、事件/能力内核；六块业务都在 `plugins/<id>/` |
| 插件生命周期 | 支持 zip / 目录安装、启用/禁用/重载、卸载、第三方插件摘要确认、`bare` / `standard` / `ops` profile |
| 服务与进程 | 条目清单、多种启动方式、看门狗、端口/进程查询、日志与事件 |
| 应用与仓库 | 本机应用导入、版本折叠、应用/仓库目录、断点续传下载、发布与分享推送 |
| 资源与笔记 | CPU/内存/磁盘/GPU/网络采集与 HTTP 心跳上报；Markdown 笔记与附件 |
| 访问形态 | 默认浏览器网页模式；`--mode window` / `--desktop` 用 Edge/Chrome 应用窗口打开 |
| pip 分发 | 主程序以 `apphub-core` wheel 发布，安装后可用 `apphub` CLI 装插件 zip 并启动服务 |

## 快速开始

### 从源码运行

```powershell
cd 40-build\10-apphub
..\..\.venv\Scripts\python.exe -m pip install -e ".[dev]"
node tools/build_plugins.mjs
cd web; npm install; npm run build; cd ..
..\..\.venv\Scripts\python.exe -m apphub.host.main
```

Windows 也可双击 `40-build\10-apphub\start.bat`。默认监听 `http://127.0.0.1:5100/`，全新数据目录默认 `profile=bare`（空架子）；需要六个官方插件时设 `$env:APPHUB_PROFILE='standard'`。

### 桌面窗口模式（Edge/Chrome）

默认是普通浏览器网页模式；显式传参后使用 Edge/Chrome 的 `--app` 打开独立窗口：

```powershell
# CLI（pip 安装后）
apphub serve --mode window
# 或
apphub serve --desktop
# 最短写法
apphub --mode window

# 源码入口 / 启动脚本
..\..\.venv\Scripts\python.exe -m apphub.host.main --mode window
.\start.bat --mode window
```

窗口模式会等待端口就绪后打开 `--app=<url>`，使用 `home/.tmp/browser-profile` 隔离配置；找不到 Edge/Chrome 时自动降级到系统默认浏览器，不阻塞服务。关闭浏览器窗口不会自动停止后端，用 Ctrl+C（或结束进程）停止服务。

### pip 安装与 CLI 装插件

```powershell
# 在源码树构建 wheel（会先构建插件与前端）
cd 40-build\10-apphub
..\..\.venv\Scripts\python.exe tools/build_release.py

# 新环境安装
python -m pip install dist\apphub_core-0.1.0-py3-none-any.whl
apphub init --home .\my-hub --profile standard
apphub --home .\my-hub plugin install .\packages\apphub-notes-1.0.0.zip
apphub --home .\my-hub plugin list
apphub --home .\my-hub serve --mode window
```

第三方插件必须显式确认摘要与权限：

```powershell
apphub --home .\my-hub plugin install .\demo-plugin-1.0.0.zip --consent
```

发布前验证命令与详细步骤见 [《发布与安装》](60-deliver/发布与安装.md)。

## 插件架构

| 组成 | 位置 | 职责 |
| --- | --- | --- |
| 通用壳 | `src/apphub/` | 插件宿主内核、壳 HTTP 路由、槽位分发、MCP 壳工具、`plugin_sdk` 契约包 |
| `apphub-services` | `plugins/apphub-services/` | 服务和进程：清单、起停、看门狗、端口/进程查询 |
| `apphub-events` | `plugins/apphub-events/` | 事件日志：环形缓冲与可选持久化 |
| `apphub-resource` | `plugins/apphub-resource/` | 资源监控：CPU/内存/磁盘/GPU/网络采集与上报 |
| `apphub-notes` | `plugins/apphub-notes/` | 笔记：Markdown 正文、附件与偏好 |
| `apphub-apps` | `plugins/apphub-apps/` | 应用和仓库：应用、仓库源、传输、发布/分享、部署绑定 |
| `apphub-theme` | `plugins/apphub-theme/` | 皮肤样式：主题三档、皮肤注册表、品牌标题/图标 |

壳与插件的字段级约定见 [《插件契约》](30-design/插件契约.md)，设计理念见 [《架构与插件理念》](30-design/架构与插件理念.md)，接口总表见 [《API契约》](30-design/API契约.md)。

## 仓库结构

本仓库按 AIDash 的编号工作流组织：

```text
apphub/
├─ README.md / README.en.md / CONTRIBUTING.md / SECURITY.md / LICENSE
├─ AGENTS.md
├─ 00-admin/                 管理记录、文档约定、变更登记
├─ 10-input/                 外部输入与只读参考资料
├─ 20-spec/                  需求与验收判据（唯一需求事实源）
├─ 30-design/                架构、契约、接口、迁移、前端与设计决策
├─ 40-build/                 唯一代码与构建区
│  ├─ 00-platform/           构建与检查工具说明
│  └─ 10-apphub/             主程序、官方插件、前端、工具、默认配置
├─ 50-verify/                测试约束、测试记录与验收报告
├─ 60-deliver/               发布、pip 安装、现场部署与回退
├─ 70-operate/               手动验收、已知坑与故障处置
├─ 80-derived/               构建产物说明（wheel/插件包不入库）
└─ 90-archive/               历史归档说明
```

## 开发与测试

```powershell
cd 40-build\10-apphub
..\..\.venv\Scripts\python.exe -m pytest -p no:warnings
node tools/build_plugins.mjs
..\..\.venv\Scripts\python.exe tools/typecheck_plugins.py
Push-Location web; npx vue-tsc -p tsconfig.json --noEmit; npx vitest run; npm run build; Pop-Location
node tools/ui_e2e_check.mjs
```

详细开发与调试步骤见 [《插件开发与测试调试指南》](30-design/插件开发与测试调试指南.md)，让新对话 AI 直接开工用 [《Agent 开发插件提示词》](30-design/Agent开发插件提示词.md)。

## 配置与数据

- 源码树默认 home：`40-build/10-apphub/`；pip 安装默认 home：`APPHUB_HOME`，否则平台用户数据目录（Windows `%APPDATA%/apphub`）。
- 启动参数、环境变量、默认配置与 CLI 命令见 [《发布与安装》](60-deliver/发布与安装.md) 和 [《API契约》](30-design/API契约.md)。
- 访问令牌、监听地址修改见控制台「设置 → 通用与访问」；非 loopback 监听必须设置令牌。
- 不把 `config/console-settings.json`、`config/credentials.json`、`config/services.local.yaml`、`data/`、`logs/` 提交到版本库。

## 已知限制

- 插件 Python 与壳同进程，没有沙箱；只安装可信来源插件。
- 只在 Windows 上完成完整实跑；Linux/macOS 逻辑同构，部署前需按 [《手动验收》](70-operate/手动验收.md) 复测。
- 不支持一条命令拉一组条目；跨机部署与 systemd 托管见 [《现场部署与升级》](60-deliver/现场部署与升级.md)。

## 文档导航

| 想了解 | 文档 |
| --- | --- |
| 架构总览与术语表 | [《架构总览》](30-design/架构总览.md) |
| 需求与验收边界 | [《需求与验收判据》](20-spec/需求与验收判据.md) |
| 架构与插件理念 | [《架构与插件理念》](30-design/架构与插件理念.md) |
| 插件字段契约 | [《插件契约》](30-design/插件契约.md) |
| HTTP 接口 | [《API契约》](30-design/API契约.md) |
| 设计与决策记录 | [《设计决策记录》](30-design/设计决策记录.md) |
| 前端与共享视觉层 | [《界面与前端说明》](30-design/界面与前端说明.md) |
| 开源边界与安全 | [《安全与开源边界》](30-design/安全与开源边界.md) |
| 测试约束与结果 | [《测试与质量约束》](50-verify/测试与质量约束.md)、[《验收报告》](50-verify/验收报告.md) |
| 发布、pip、CLI | [《发布与安装》](60-deliver/发布与安装.md) |
| 手动验收与排障 | [《手动验收》](70-operate/手动验收.md)、[《已知坑与故障处置》](70-operate/已知坑与故障处置.md) |
| 写作与文档规范 | [《写作规范》](00-admin/写作规范.md) |

## License

[MIT](LICENSE)。安全边界见 [《安全说明》](SECURITY.md)。
