// apphub-theme 插件 ESM 入口：构建后导出名保持不变，壳按 manifest 的 componentExport 选取。
// 默认导出主题按钮（兼容旧入口默认导出），具名导出供 slots/settingsTabs 引用。
export { default } from './ThemeButton.vue'
export { default as ThemeButton } from './ThemeButton.vue'
export { default as Settings } from './Settings.vue'
