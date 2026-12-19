<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import Icon from '@/ui/Icon.vue'
import { describeError, request, UPLOAD_TIMEOUT_MS } from '@/api/http'
import { refreshPlugins, shellState } from '@/store/shell'

/**
 * 通用架子首页。
 *
 * 两个使用场景：
 * 1. `/` 没有任何插件认领时由动态路由挂上来（「尚未安装会认领首页的插件」）；
 * 2. 插件管理里也可作为安装引导（列出 packages/ 下的官方包，一键安装）。
 *
 * 安装成功后只需 `refreshPlugins()`：后端 revision 变化会让壳重算路由，
 * 新插件若认领了 `/`，本页自然被插件首页替换，不需要手动跳转。
 */

const router = useRouter()

interface AvailablePackage {
  packageId: string
  pluginId: string
  name: string
  version: string
  description: string
  installed: boolean
}

const packages = ref<AvailablePackage[]>([])
const loading = ref(false)
const loadError = ref('')
const installing = reactive<Record<string, boolean>>({})

const installedCount = computed(() => shellState.plugins.length)
const profileLabel = computed(() => shellState.profile || '未读取')

function asString(value: unknown): string {
  return typeof value === 'string' ? value : value == null ? '' : String(value)
}

/**
 * 兼容后端 available 回包可能出现的几种形状：
 * `data` 直接是数组，或 `{packages: [...]}`；字段名优先读 `package_id`，
 * 没有时用 `dir_name`（`<id>@<version>`）兜底。
 */
function normalizePackages(raw: any): AvailablePackage[] {
  const list: any[] = Array.isArray(raw)
    ? raw
    : Array.isArray(raw?.packages)
      ? raw.packages
      : Array.isArray(raw?.items)
        ? raw.items
        : []
  const installedPluginIds = new Set(shellState.plugins.map((plugin) => plugin.id))
  const installedRefs = new Set(
    shellState.plugins.map((plugin) => `${plugin.id}@${plugin.version ?? ''}`),
  )

  return list
    .filter((item) => item && typeof item === 'object')
    .map((item) => {
      const dirName = asString(item.dir_name ?? item.dirName)
      const rawId = asString(item.plugin_id ?? item.id ?? item.pluginId)
      const rawVersion = asString(item.version)
      const dirId = dirName.includes('@') ? dirName.split('@')[0] : dirName
      const dirVersion = dirName.includes('@') ? dirName.slice(dirName.indexOf('@') + 1) : ''
      const pluginId = rawId || dirId || asString(item.package_id ?? item.packageId)
      const version = rawVersion || dirVersion
      const packageId =
        asString(item.package_id ?? item.packageId) || dirName || (version ? `${pluginId}@${version}` : pluginId)
      const installed =
        typeof item.installed === 'boolean'
          ? item.installed
          : installedRefs.has(`${pluginId}@${version}`) || installedPluginIds.has(pluginId)
      return {
        packageId,
        pluginId,
        name: asString(item.name) || asString(item.label) || pluginId,
        version,
        description: asString(item.description),
        installed,
      }
    })
    .filter((item) => Boolean(item.packageId))
}

async function loadAvailable(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const data = await request<unknown>('/api/plugins/available')
    packages.value = normalizePackages(data)
  } catch (error) {
    loadError.value = describeError(error)
  } finally {
    loading.value = false
  }
}

async function installPackage(pkg: AvailablePackage): Promise<void> {
  const key = pkg.packageId
  if (installing[key]) return
  installing[key] = true
  try {
    await request('/api/plugins/install', {
      method: 'POST',
      body: { package_id: pkg.packageId },
      // 解压拷贝插件包可能比普通接口慢，给足 60s（与上传安装包同一口径）。
      timeoutMs: UPLOAD_TIMEOUT_MS,
    })
    ElMessage.success(`已安装 ${pkg.name || pkg.pluginId || pkg.packageId}`)
    // 壳重拉插件快照并重算路由/导航/设置 Tab；若插件认领 `/`，本页会被新首页替换。
    await refreshPlugins()
    await loadAvailable()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    installing[key] = false
  }
}

function goPluginManager(): void {
  void router.push('/settings?tab=plugin-manager')
}

function retry(): void {
  void loadAvailable()
}

onMounted(() => {
  void loadAvailable()
})
</script>

<template>
  <section class="card plugin-welcome">
    <header class="welcome-head">
      <div class="welcome-mark">
        <Icon name="layers" :size="26" />
      </div>
      <div class="welcome-heading">
        <h1 class="welcome-title">通用架子</h1>
        <p class="welcome-desc">尚未安装会认领首页的插件</p>
      </div>
    </header>

    <div class="welcome-meta">
      <span class="welcome-chip">已安装插件 {{ installedCount }} 个</span>
      <span class="welcome-chip">Profile：{{ profileLabel }}</span>
      <span v-if="shellState.safeMode" class="welcome-chip is-warn">安全模式：插件 Python 未执行</span>
    </div>

    <div class="welcome-actions">
      <button class="btn btn-primary" type="button" @click="goPluginManager">
        <Icon name="gear" :size="14" />去插件管理
      </button>
      <button class="btn" type="button" :disabled="loading" @click="retry">
        <Icon name="refresh" :size="14" />{{ loading ? '读取中…' : '刷新可用插件' }}
      </button>
    </div>

    <div class="welcome-section-head">
      <h2>可一键安装的官方插件</h2>
      <span class="welcome-section-note">来自后端 packages/ 目录</span>
    </div>

    <div v-if="loadError" class="welcome-error" role="alert">
      <span>{{ loadError }}</span>
      <button class="btn" type="button" @click="retry">重试</button>
    </div>
    <div v-else-if="loading && !packages.length" class="welcome-empty">正在读取可安装插件…</div>
    <div v-else-if="!packages.length" class="welcome-empty">
      packages/ 目录下还没有可一键安装的插件包；也可以在「插件管理」里从本地 zip 安装。
    </div>
    <div v-else class="welcome-grid">
      <article v-for="pkg in packages" :key="pkg.packageId" class="welcome-card">
        <div class="welcome-card-main">
          <div class="welcome-card-title">
            {{ pkg.name }}
            <span v-if="pkg.version" class="welcome-card-version">v{{ pkg.version }}</span>
          </div>
          <div class="welcome-card-id">{{ pkg.pluginId || pkg.packageId }}</div>
          <p v-if="pkg.description" class="welcome-card-desc">{{ pkg.description }}</p>
        </div>
        <button v-if="pkg.installed" class="btn" type="button" disabled>已安装</button>
        <button
          v-else
          class="btn btn-primary"
          type="button"
          :disabled="Boolean(installing[pkg.packageId])"
          @click="installPackage(pkg)"
        >
          {{ installing[pkg.packageId] ? '安装中…' : '一键安装' }}
        </button>
      </article>
    </div>
  </section>
</template>

<style scoped>
.plugin-welcome {
  max-width: 980px;
  margin: 8px auto 24px;
  padding: 22px 24px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.welcome-head {
  display: flex;
  align-items: center;
  gap: 14px;
}

.welcome-mark {
  width: 48px;
  height: 48px;
  display: grid;
  place-items: center;
  border-radius: var(--r-card);
  background: var(--accent-soft);
  color: var(--accent);
}

.welcome-title {
  margin: 0;
  font-size: 20px;
}

.welcome-desc {
  margin: 4px 0 0;
  color: var(--muted);
  font-size: 13px;
}

.welcome-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.welcome-chip {
  display: inline-flex;
  align-items: center;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--raised);
  color: var(--muted);
  font-size: 12px;
}

.welcome-chip.is-warn {
  background: var(--warn-bg);
  color: var(--warn-ink);
}

.welcome-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.welcome-section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  padding-top: 6px;
  border-top: 1px solid var(--rule);
}

.welcome-section-head h2 {
  margin: 0;
  font-size: 15px;
}

.welcome-section-note {
  color: var(--faint);
  font-size: 12px;
}

.welcome-empty {
  padding: 18px;
  border: 1px dashed var(--border);
  border-radius: var(--r-card);
  color: var(--muted);
  font-size: 13px;
  text-align: center;
}

.welcome-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--fault);
  border-radius: var(--r-card);
  background: var(--fault-bg);
  color: var(--fault-ink);
  font-size: 13px;
}

.welcome-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 12px;
}

.welcome-card {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 12px;
  padding: 14px;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--raised);
}

.welcome-card-title {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-weight: 600;
  font-size: 14px;
}

.welcome-card-version {
  color: var(--muted);
  font-weight: 400;
  font-size: 12px;
}

.welcome-card-id {
  margin-top: 2px;
  color: var(--faint);
  font-size: 12px;
}

.welcome-card-desc {
  margin: 6px 0 0;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.5;
}

.welcome-card .btn {
  align-self: flex-start;
}
</style>
