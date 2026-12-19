<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { Card, Icon, StatusPill, describeError, formatClock, formatRelative } from '@apphub/sdk'
import type { ResourceConfig, ResourceConfigPatch, ResourceView } from './api/resource'
import { fetchResource, reportNow, updateResourceConfig } from './api/resource'

/**
 * 资源上报配置表单（资源屏与「资源监控」设置 Tab 共用）。
 *
 * 两种用法：
 * - 受控（资源屏）：传 `view` 与 `onChanged`，父屏负责读取与 5s 轮询；本组件只把
 *   服务端事实交回父屏，轮询/切开关都不会冲掉用户正在编辑的表单；
 * - 自取（设置 Tab）：不传 `view`，组件内部 `GET /api/resource` 并自己维护状态。
 *
 * 行为与老资源屏一致：开关立刻 PUT 只送 `{enabled}`；保存只先发可编辑字段，
 * token 写-only 留空时不传（后端把空串当清空，所以必须整个字段不传）。
 * 配置落 `config/resource-report.json`，走的是原 `/api/resource*` 业务端点。
 */

const props = defineProps<{
  view?: ResourceView | null
  onChanged?: (next: ResourceView) => void
}>()

/** 与后端 `MIN_INTERVAL_S` / `MAX_INTERVAL_S` 同口径，先在界面上挡一次。 */
const MIN_INTERVAL_S = 1
const MAX_INTERVAL_S = 300

/** 不传 view 时（设置 Tab）由组件自己拉取与持有服务端视图。 */
const localView = ref<ResourceView | null>(null)
const loading = ref(false)
const loadError = ref('')
const saving = ref(false)
const toggling = ref(false)
const reporting = ref(false)

const standalone = computed(() => props.view === undefined)
const currentView = computed<ResourceView | null>(() =>
  standalone.value ? localView.value : (props.view ?? null),
)
const config = computed(() => currentView.value?.config ?? null)
const payload = computed(() => currentView.value?.payload ?? null)
const report = computed(() => currentView.value?.report ?? null)
const enabled = computed(() => config.value?.enabled ?? false)
const tokenSet = computed(() => config.value?.token_set ?? false)

/** 表单里只放「可编辑」的字段；`token` 是写-only 的，永远不回填。 */
const form = reactive({
  node_id: '',
  role: '',
  url: '',
  interval_s: 10,
  include_services: true,
  token: '',
})

function fillForm(next: ResourceConfig): void {
  form.node_id = next.node_id
  form.role = next.role
  form.url = next.url
  form.interval_s = next.interval_s
  form.include_services = next.include_services
  form.token = ''
}

/**
 * 只在「首次拿到配置」时回填：轮询、切开关、立即上报后的刷新都只写服务端事实，
 * 绝不动用户正在编辑的输入框（否则 5 秒一次的回包会把输入盖回去）。
 */
let formFilled = false
watch(
  () => config.value,
  (next) => {
    if (next && !formFilled) {
      fillForm(next)
      formFilled = true
    }
  },
  { immediate: true },
)

/** 写服务端事实，不碰表单。 */
function applyFacts(next: ResourceView): void {
  if (standalone.value) localView.value = next
  props.onChanged?.(next)
}

/** 保存/清令牌后服务端已确认，表单按服务端值回填并清空 token 输入。 */
function applyView(next: ResourceView): void {
  applyFacts(next)
  fillForm(next.config)
  formFilled = true
}

/** 供父屏「刷新」按钮显式用服务端值回填表单（轮询不调用）。 */
function refill(next?: ResourceView | null): void {
  const target = next ?? currentView.value
  if (!target) return
  fillForm(target.config)
  formFilled = true
}

defineExpose({ refill })

async function load(): Promise<void> {
  if (!standalone.value) return
  loading.value = true
  loadError.value = ''
  try {
    const next = await fetchResource()
    localView.value = next
    loadError.value = ''
  } catch (error) {
    loadError.value = describeError(error)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  if (standalone.value) void load()
})

/* ------------------------------------------------------------ 动作 */

/** 开关是「立刻生效」的：不跟保存按钮绑在一起，改完马上 PUT 只这一个字段。 */
async function onToggleEnabled(value: string | number | boolean): Promise<void> {
  const next = Boolean(value)
  toggling.value = true
  try {
    // 只写事实不回填表单：用户可能刚改了本机名称还没保存，切一下开关不该把它冲掉。
    applyFacts(await updateResourceConfig({ enabled: next }))
    ElMessage.success(next ? '已开启资源上报' : '已关闭资源上报')
  } catch (error) {
    // 开关绑的是 `view.config.enabled`（不是本地变量），失败时它自己停在原位。
    ElMessage.error(describeError(error))
  } finally {
    toggling.value = false
  }
}

async function onSave(): Promise<void> {
  const interval = Number(form.interval_s)
  if (!Number.isFinite(interval) || interval < MIN_INTERVAL_S || interval > MAX_INTERVAL_S) {
    ElMessage.warning(`上报周期必须在 ${MIN_INTERVAL_S}~${MAX_INTERVAL_S} 秒之间`)
    return
  }

  const patch: ResourceConfigPatch = {
    node_id: form.node_id.trim(),
    role: form.role.trim(),
    url: form.url.trim(),
    interval_s: interval,
    include_services: form.include_services,
  }
  // 留空 = 不改：后端把空串当「清空令牌」，所以这里必须整个字段都不传。
  if (form.token) patch.token = form.token

  saving.value = true
  try {
    applyView(await updateResourceConfig(patch))
    ElMessage.success('已保存上报配置')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    saving.value = false
  }
}

/**
 * 清除令牌。
 *
 * 表单「留空=不改」是必须的（否则每次保存都得重贴令牌）；但没有清除入口时，
 * 贴错一次就再也改不掉了（后端只认空串为清空）。
 */
async function onClearToken(): Promise<void> {
  saving.value = true
  try {
    applyView(await updateResourceConfig({ token: '' }))
    ElMessage.success('已清除服务令牌')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    saving.value = false
  }
}

async function onReportNow(): Promise<void> {
  reporting.value = true
  try {
    const result = await reportNow()
    ElMessage.success(`已上报：${result.node_id}（${result.role}）`)
    // 刷新服务端事实（上报计数/最近结果）：只写事实，表单里没保存的编辑保持原样。
    try {
      applyFacts(await fetchResource())
    } catch {
      // 上报已成功；状态刷新失败不反过来报错。
    }
  } catch (error) {
    // 后端的 message 会带出真正的失败原因（令牌未配、接收端拒绝、连接失败）。
    ElMessage.error(describeError(error))
  } finally {
    reporting.value = false
  }
}

/* ------------------------------------------------------------ 反馈 */

const lastAtText = computed(() => {
  const at = report.value?.last_at
  if (typeof at !== 'number') return ''
  return `${formatClock(at)}（${formatRelative(at, Math.floor(Date.now() / 1000))}）`
})
</script>

<template>
  <div class="res-report-form">
    <div v-if="standalone && loadError" class="finding bad">
      <Icon name="alert" :size="14" />最近一次读取失败：{{ loadError }}
    </div>
    <div v-if="standalone && loading && !config" class="empty">正在读取资源上报配置…</div>

    <Card v-if="config" title="上报开关与身份" note="开关立即生效；其余字段点「保存」提交">
      <div class="res-toggle">
        <el-switch
          :model-value="enabled"
          :disabled="toggling"
          aria-label="开启资源上报"
          @change="onToggleEnabled"
        />
        <div class="res-toggle-text">
          <span class="field-label">开启上报</span>
          <span class="field-hint">
            开启后每 {{ config.interval_s }} 秒把本机资源推给
            <span class="mono">{{ config.url }}</span
            >；关闭后不再发送，但上报线程照常待命。
          </span>
        </div>
        <StatusPill :tone="enabled ? 'normal' : 'off'" :text="enabled ? '已开启' : '已关闭'" />
      </div>

      <div class="form-row">
        <label class="field">
          <span class="field-label">本机名称</span>
          <input
            v-model="form.node_id"
            class="input"
            type="text"
            maxlength="64"
            placeholder="留空 = 用主机名"
          />
          <span class="field-hint">接收端按它覆盖同一节点的最新值；当前上报为 {{ payload?.node_id }}</span>
        </label>
        <label class="field">
          <span class="field-label">本机角色</span>
          <input v-model="form.role" class="input" type="text" maxlength="32" placeholder="部署中枢" />
          <span class="field-hint">最多 32 字符，显示在接收端的节点卡片上</span>
        </label>
      </div>

      <div class="form-row">
        <label class="field">
          <span class="field-label">上报地址</span>
          <input
            v-model="form.url"
            class="input"
            type="url"
            placeholder="http://127.0.0.1:8008/api/resources/heartbeat"
          />
          <span class="field-hint">必须以 http:// 或 https:// 开头</span>
        </label>
        <label class="field">
          <span class="field-label">上报周期（秒）</span>
          <input
            v-model.number="form.interval_s"
            class="input"
            type="number"
            :min="MIN_INTERVAL_S"
            :max="MAX_INTERVAL_S"
            step="1"
          />
          <span class="field-hint">{{ MIN_INTERVAL_S }}~{{ MAX_INTERVAL_S }} 秒，后端按它唤醒上报线程</span>
        </label>
      </div>

      <div class="form-row">
        <label class="field">
          <span class="field-label">
            服务令牌
            <em class="dim">{{ tokenSet ? '已配置' : '未配置' }}</em>
          </span>
          <input
            v-model="form.token"
            class="input"
            type="password"
            autocomplete="new-password"
            :placeholder="tokenSet ? '已配置，留空表示不改' : '未配置：填接收端的服务令牌'"
          />
          <span class="field-hint">与接收端的服务令牌一致；后端不回明文，也不写进页面</span>
        </label>
        <div class="field">
          <span class="field-label">扩展监视</span>
          <label class="filter-switch">
            <el-switch v-model="form.include_services" aria-label="上报扩展监视" />
            <span>上报条目摘要、IP 与网速</span>
          </label>
          <span class="field-hint">关掉后 payload 里没有 extensions 字段（不是给空数组）</span>
        </div>
      </div>

      <div class="res-actions">
        <button class="btn btn-primary" type="button" :disabled="saving" @click="onSave">
          <Icon name="check" :size="14" />保存
        </button>
        <button
          v-if="tokenSet"
          class="btn btn-text"
          type="button"
          :disabled="saving"
          @click="onClearToken"
        >
          清除令牌
        </button>
        <button class="btn" type="button" :disabled="reporting" @click="onReportNow">
          <Icon name="upload" :size="14" />{{ reporting ? '上报中…' : '立即上报' }}
        </button>
        <span class="field-hint">令牌留空 = 不改；要清掉用「清除令牌」；开关关着也能立即上报一次</span>
      </div>

      <p v-if="report?.last_error" class="res-form-feedback is-fault">
        最近一次上报失败：{{ report.last_error }}
      </p>
      <p v-else-if="lastAtText" class="res-form-feedback">最近一次上报：{{ lastAtText }}</p>
    </Card>
  </div>
</template>

<style scoped>
.res-report-form {
  display: contents;
}

.res-form-feedback {
  margin: 10px 0 0;
  color: var(--muted);
  font-size: 12px;
  overflow-wrap: anywhere;
}

.res-form-feedback.is-fault {
  color: var(--fault);
}
</style>
