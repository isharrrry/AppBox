import { createRouter, createWebHashHistory, type RouteRecordRaw } from 'vue-router'

/**
 * 壳的静态路由只剩「设置」与兜底重定向；业务屏全部由插件在运行时经
 * `store/shell.ts` 的 `installPluginRoutes()` 用 `router.addRoute()` 动态挂载。
 *
 * 关于运行形态（诚实修正旧承诺）：
 * 本工具正式形态由后端同源 HTTP 托管，或开发期走 Vite dev HTTP。拆成多文件 ESM 后，
 * 浏览器在 `file://` 下会因 CORS 拦截跨文件动态 `import()`，因此**不再承诺**双击
 * `dist/index.html` 能用完整插件功能（静态壳页面可以打开，但插件加载会失败）。
 *
 * hash 路由仍保留：任何静态前缀下都不需要服务端回退规则，也不需要后端重写路径。
 */

/**
 * 判断 `/` 是否已经有真实路由（插件认领的首页或通用架子欢迎页）。
 * 动态路由安装前可能只有兜底路由；此时兜底改去 `/settings`，避免 `/` → `/` 的无限重定向。
 */
function hasRootRoute(): boolean {
  return router.getRoutes().some((record) => record.path === '/' && record.name !== 'shell:not-found')
}

const STATIC_ROUTES: RouteRecordRaw[] = [
  // 设置屏是壳自身页面（Tab 容器 + 通用与访问 + 插件管理），不随插件启停消失。
  // 用动态 import：既减小首屏，也避免 router ↔ store/shell ↔ screens/Settings 的静态循环依赖。
  {
    path: '/settings',
    name: 'shell:settings',
    component: () => import('@/screens/Settings.vue'),
    meta: { title: '设置' },
  },
  // 未知路径兜底：有首页回首页，首页还没挂上（壳启动早期）回设置，绝不留下空白页。
  {
    path: '/:pathMatch(.*)*',
    name: 'shell:not-found',
    redirect: () => (hasRootRoute() ? '/' : '/settings'),
  },
]

export const router = createRouter({
  history: createWebHashHistory(),
  routes: STATIC_ROUTES,
})
