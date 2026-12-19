// 最小演示插件的 ESM 入口。构建后导出名保持不变，壳通过 componentExport 选取对应组件。
export { default as DemoPage } from './DemoPage.vue'
export { default as Settings } from './Settings.vue'
export { default as TopbarAction } from './TopbarAction.vue'
export { default } from './DemoPage.vue'
