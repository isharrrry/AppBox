<script setup lang="ts">
import { Icon, PageHead } from '@apphub/sdk'
import ResourceReportForm from './ResourceReportForm.vue'

/**
 * 「资源监控」设置 Tab（§6.2 资源上报配置行）。
 *
 * 不走 `/api/plugins/apphub-resource/settings` 通用设置通道，也不给 schema：
 * 配置读写复用原有业务端点 `GET/PUT /api/resource*`，落 `config/resource-report.json`，
 * 与资源屏同一状态源；表单自带保存与「立即上报」，这里不再叠加壳底部保存栏。
 */
</script>

<template>
  <div class="page">
    <PageHead
      title="资源监控"
      sub="本机资源采集与上报配置：开关、上报地址、令牌、周期与扩展监视"
    />

    <p class="res-settings-note">
      <Icon name="info" :size="14" />
      <span>
        配置走原有 <code>GET/PUT /api/resource*</code> 端点，落
        <code>config/resource-report.json</code>，与「资源」屏读写同一份状态源（本 Tab 保存后资源屏也会看到）。
      </span>
    </p>

    <ResourceReportForm />
  </div>
</template>

<style scoped>
.res-settings-note {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin: 0 0 12px;
  color: var(--muted);
  font-size: 12.5px;
  line-height: 1.5;
}

.res-settings-note code {
  font-family: var(--font-mono);
}
</style>
