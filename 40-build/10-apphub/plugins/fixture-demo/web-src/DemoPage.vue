<script setup lang="ts">
import { PageHead, usePluginCtx } from '@apphub/sdk'

// usePluginCtx 由壳的 PluginView 通过 provide(PLUGIN_CTX_KEY) 注入；
// 插件不直接摸 localStorage / DOM，统一经 ctx 使用宿主能力。
const ctx = usePluginCtx()
</script>

<template>
  <div class="demo-page">
    <PageHead title="演示插件" sub="fixture-demo 最小示例页面" />
    <section class="demo-card">
      <p class="demo-kicker">插件前端已通过共享运行时加载。</p>
      <p class="demo-meta">当前插件：{{ ctx.pluginId }}</p>
    </section>
  </div>
</template>

<style scoped>
.demo-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.demo-card {
  padding: 16px;
  border: 1px solid var(--app-border, #d9e2e8);
  border-radius: 10px;
  background: var(--app-surface, #fff);
}

.demo-kicker {
  margin: 0 0 6px;
  font-weight: 600;
}

.demo-meta {
  margin: 0;
  color: var(--app-text-muted, #5b6b76);
  font-size: 13px;
}
</style>
