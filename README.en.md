# apphub

> Repositories: [Gitee](https://gitee.com/the50w/appbox) · [GitHub](https://github.com/isharrrry/apphub) | Releases: [GitHub Releases](https://github.com/isharrrry/apphub/releases)

![CI](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Node](https://img.shields.io/badge/Node-22-339933?logo=node.js&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)
![pip](https://img.shields.io/badge/pip-apphub--core-3776AB?logo=pypi&logoColor=white)

apphub is a local control console for managing services, processes, ports, applications, repositories and plugins. The shell provides authentication, a unified response envelope, plugin lifecycle management, slot routing, events/capabilities and an MCP bridge; all business features ship as standard plugins under `plugins/<id>/`.

## Quick start

```powershell
cd 40-build\10-apphub
..\..\.venv\Scripts\python.exe -m pip install -e ".[dev]"
node tools/build_plugins.mjs
cd web; npm install; npm run build; cd ..
..\..\.venv\Scripts\python.exe -m apphub.host.main
```

The console listens on `http://127.0.0.1:5100/` by default. Use `--mode window` (or `--desktop`) to open it in an Edge/Chrome app window; the default mode is a normal browser web console.

## pip package and plugin CLI

```powershell
..\..\.venv\Scripts\python.exe tools/build_release.py
python -m pip install dist\apphub_core-0.1.0-py3-none-any.whl
apphub init --home .\my-hub --profile standard
apphub --home .\my-hub plugin install .\packages\apphub-notes-1.0.0.zip
apphub --home .\my-hub serve --mode window
```

## Layout and docs

The repository uses the numbered workflow layout (`00-admin` … `90-archive`). Start with:

- [《README》](README.md)
- [《架构总览》](30-design/架构总览.md)
- [《插件契约》](30-design/插件契约.md)
- [《插件开发与测试调试指南》](30-design/插件开发与测试调试指南.md)
- [《发布与安装》](60-deliver/发布与安装.md)
- [《验收报告》](50-verify/验收报告.md)

License: [MIT](LICENSE).
