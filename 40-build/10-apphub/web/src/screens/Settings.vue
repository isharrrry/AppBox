<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import Icon from '@/ui/Icon.vue'
import PageHead from '@/ui/PageHead.vue'
import GeneralTab from '@/shell-settings/GeneralTab.vue'
import PluginManagerTab from '@/shell-settings/PluginManagerTab.vue'
import PluginSettingsTab from '@/shell-settings/PluginSettingsTab.vue'
import { settingsTabItems, type ShellSettingsTabItem } from '@/store/shell'

/**
 * 设置页：只做 Tab 容器。
 *
 * - Tab 列表来自 `settingsTabItems`：固定「通用与访问」「插件管理」+ 各插件 settingsTab；
 * - URL 用 `?tab=<id>` 同步（hash 路由 query），非法/已消失的 tab 回退 `general`；
 * - 插件被禁用/卸载导致当前插件 Tab 消失时，自动切回 `general` 并提示配置已保留；
 * - 已访问过的 Tab 用 `v-show` 保持挂载，切换 Tab 不丢未保存输入（按需挂载）；
 * - 业务设置卡（仓库/品牌/服务标签等）全部由插件自己的设置 Tab 承接，壳不再静态引用。
 */

const route = useRoute()
const router = useRouter()

const tabs = computed(() => settingsTabItems.value)
const tabMap = computed(() => new Map(tabs.value.map((tab) => [tab.id, tab])))

const activeTabId = ref('general')
const visitedTabs = ref<string[]>([])

function requestedTabId(): string {
  // 单测可能不装 router 直接 mount 设置页：此时查不到 route，按无 query 处理。
  const raw = route?.query?.tab
  const value = Array.isArray(raw) ? raw[0] : raw
  return typeof value === 'string' ? value.trim() : ''
}

function ensureVisited(id: string): void {
  if (!visitedTabs.value.includes(id)) visitedTabs.value = [...visitedTabs.value, id]
}

function setActive(id: string): void {
  const next = tabMap.value.has(id) ? id : 'general'
  activeTabId.value = next
  ensureVisited(next)
}

function syncQuery(id: string): void {
  if (!route || !router) return
  if (requestedTabId() === id) return
  void router.replace({ path: route.path, query: { ...route.query, tab: id } })
}

function selectTab(id: string): void {
  if (!tabMap.value.has(id)) return
  setActive(id)
  syncQuery(id)
}

const visitedTabPanels = computed(() =>
  visitedTabs.value
    .map((id) => tabMap.value.get(id))
    .filter((tab): tab is ShellSettingsTabItem => Boolean(tab)),
)

/**
 * 记住上一轮见过的 Tab id：用来区分「首次打开就是非法 query」（静默回退）
 * 与「原本存在的插件 Tab 被禁用/卸载后消失」（提示配置已保留）。
 */
let knownIds = new Set<string>()

watch(
  [() => route?.query?.tab, () => tabs.value.map((tab) => tab.id).join('\u0001')],
  () => {
    const incoming = new Set(tabMap.value.keys())
    const vanished = [...knownIds].filter((id) => !incoming.has(id))
    knownIds = incoming

    // 已消失的 Tab 不再保留面板，避免插件被禁用后旧 PluginView 还挂在 DOM 里。
    visitedTabs.value = visitedTabs.value.filter((id) => incoming.has(id))

    const raw = requestedTabId()
    const active = activeTabId.value

    if (raw && incoming.has(raw)) {
      setActive(raw)
      return
    }

    if (raw && !incoming.has(raw)) {
      const wasVanished = vanished.includes(raw) || vanished.includes(active)
      setActive('general')
      if (wasVanished) ElMessage.info('该插件设置已收起（配置已保留）')
      syncQuery('general')
      return
    }

    // 没有 query（或 query 已被清掉）：回到通用与访问。
    if (!incoming.has(active)) {
      const wasPluginTab = active !== 'general' && active !== 'plugin-manager'
      setActive('general')
      if (wasPluginTab) ElMessage.info('该插件设置已收起（配置已保留）')
      return
    }
    // 没有 query 时固定展示「通用与访问」，同时确保它进入已挂载列表（初始 /settings 没有 query）。
    setActive('general')
  },
  { immediate: true },
)
</script>

<template>
  <div class="page settings-page">
    <PageHead title="设置" sub="控制台访问与监听、插件管理，以及各插件自己的设置" />

    <div class="settings-tabs" role="tablist" aria-label="设置分类">
      <template v-for="(tab, index) in tabs" :key="tab.id">
        <span
          v-if="index > 0 && !tab.isCore && tabs[index - 1]?.isCore"
          class="settings-tabs-divider"
          aria-hidden="true"
        ></span>
        <button
          class="settings-tab"
          :class="{ 'is-active': activeTabId === tab.id }"
          type="button"
          role="tab"
          :aria-selected="activeTabId === tab.id"
          :data-settings-tab="tab.id"
          @click="selectTab(tab.id)"
        >
          <Icon :name="tab.icon || 'gear'" :size="15" />
          <span>{{ tab.title }}</span>
        </button>
      </template>
    </div>

    <div class="settings-tab-panels">
      <div
        v-for="tab in visitedTabPanels"
        :key="tab.id"
        v-show="activeTabId === tab.id"
        class="settings-tab-panel"
        role="tabpanel"
        :aria-label="tab.title"
        :data-tab-panel="tab.id"
      >
        <GeneralTab v-if="tab.id === 'general'" />
        <PluginManagerTab v-else-if="tab.id === 'plugin-manager'" />
        <PluginSettingsTab v-else :tab="tab" @go-manager="selectTab('plugin-manager')" />
      </div>
    </div>
  </div>
</template>
