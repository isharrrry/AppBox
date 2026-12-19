/// <reference types="vite/client" />

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<Record<string, unknown>, Record<string, unknown>, unknown>
  export default component
}

declare module '@shared/icons.json' {
  const value: Record<string, string>
  export default value
}

// 共享脚本没有类型声明：这里按「只引入副作用」处理，
// 需要调用时通过 window.ASTip 访问，不伪造类型。
declare module '@shared/ui.js'
