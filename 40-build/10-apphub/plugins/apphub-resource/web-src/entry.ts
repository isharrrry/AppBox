/**
 * 资源监控插件 Web 入口。
 *
 * manifest 的 `routes[].componentExport = "default"`、`settingsTabs[].componentExport
 * = "Settings"`，由壳 `PluginView` 动态 import `web/index.mjs` 后按名字取组件。
 */
export { default } from './Resource.vue'
export { default as Settings } from './Settings.vue'
