<script setup lang="ts">
import { usePluginCtx } from '@apphub/sdk'

const ctx = usePluginCtx()
</script>

<template>
  <button type="button" class="demo-topbar-action" @click="ctx.ui.toast('演示插件已就绪')">
    演示插件
  </button>
</template>

<style scoped>
.demo-topbar-action {
  padding: 4px 10px;
  border: 1px solid var(--app-border, #d9e2e8);
  border-radius: 999px;
  background: transparent;
  color: inherit;
  font-size: 12px;
  cursor: pointer;
}
</style>
