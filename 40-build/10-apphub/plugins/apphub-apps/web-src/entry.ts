/**
 * 应用和仓库插件 Web 入口。
 *
 * manifest 的 `routes` 按 `componentExport` 取 `default`（应用）与 `Repositories`（仓库），
 * `settingsTabs[].componentExport` 取 `Settings`（「应用和仓库」设置 Tab）。
 * 壳 `PluginView` 动态 import `web/index.mjs` 后按名字取组件，所以这里导出名必须与 manifest 对齐。
 */
export { default } from './Apps.vue'
export { default as Repositories } from './Repositories.vue'
export { default as Settings } from './AppsSettings.vue'
