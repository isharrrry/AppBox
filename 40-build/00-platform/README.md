# 00-platform · 构建与检查约定

apphub 当前是单工程（`40-build/10-apphub/`），Python/前端/插件构建配置都随工程自包含，便于直接 `pip wheel` 与 npm 构建。

约束：

- 配置文件集中在 `10-apphub/`（`pyproject.toml`、`web/package.json`、`web/vite.config.ts`、`web/vitest.config.ts`、`tools/build_plugins.mjs`）。
- 共享视觉层在 `10-apphub/web/shared/`，由壳与插件通过 `@shared/*` 引用。
- 发布脚本 `10-apphub/tools/build_release.py` 依次构建插件、前端与 wheel；验证脚本 `10-apphub/tools/verify_release.py` 在临时 venv 中验证安装、CLI 装插件与首页。
