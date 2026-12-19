<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { Icon, describeError } from '@apphub/sdk'
import type { TickResult } from './api/services'
import { backendDown, runTick, state } from './store/console'

/**
 * 顶栏动作槽（`shell.topbar.actions`）：「立即检查」按钮。
 *
 * 与看门狗线程共用同一把锁，撞车时后端回 `busy:true`（本轮跳过），
 * 这不是错误，提示要如实说「上一轮还没结束」。
 */

async function onTick(): Promise<void> {
  try {
    const result = await runTick()
    if (result.busy) ElMessage.info('上一轮检查还没结束，本轮已跳过')
    else ElMessage.success(summarize(result))
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

function summarize(result: TickResult): string {
  const parts = [`状态变化 ${result.changed.length}`, `值守补拉 ${result.watchdog.length}`]
  if (result.errors.length) parts.push(`失败 ${result.errors.length}`)
  return `已检查：${parts.join(' · ')}`
}
</script>

<template>
  <button class="btn btn-primary" type="button" :disabled="state.ticking || backendDown" @click="onTick">
    <Icon name="refresh" :size="14" />{{ state.ticking ? '检查中…' : '立即检查' }}
  </button>
</template>
