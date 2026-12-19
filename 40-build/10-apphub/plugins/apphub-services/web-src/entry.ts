/**
 * 服务和进程插件 Web 入口。
 *
 * manifest 引用名：
 * - `routes`: `/` → `default`（Services.vue）、`/ports` → `Ports`（Ports.vue）；
 * - `settingsTabs`: `apphub-services` → `Settings`；
 * - `slots`: `shell.topbar.status` → `TopbarStatus`、`shell.topbar.actions` → `TopbarActions`。
 */
export { default } from './Services.vue'
export { default as Ports } from './Ports.vue'
export { default as Settings } from './ServicesSettings.vue'
export { default as TopbarStatus } from './WatchPill.vue'
export { default as TopbarActions } from './TickButton.vue'
