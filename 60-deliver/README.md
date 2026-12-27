# 60-deliver · 发布与部署

| 文档 | 用途 |
| --- | --- |
| [《发布与安装》](发布与安装.md) | 构建 wheel、pip 安装、CLI 装插件、桌面窗口模式、环境变量 |
| [《现场部署与升级》](现场部署与升级.md) | Linux systemd 托管、升级、备份与回退 |

发布件默认输出到 `40-build/10-apphub/dist/`（wheel、Windows zip、Linux tar.gz、SHA256SUMS）与 `40-build/10-apphub/packages/`（官方插件 zip），均不提交版本库。
