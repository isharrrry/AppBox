<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import Card from '@/ui/Card.vue'
import Icon from '@/ui/Icon.vue'
import type { ConsoleSettings, ConsoleSettingsPatch, ConsoleSettingsSaved } from '@/api/settings'
import { fetchConsoleSettings, updateConsoleSettings } from '@/api/settings'
import { apiStatus, describeError, getToken, request, setToken } from '@/api/http'
import { notifyPluginsChanged } from '@/store/shell'

/**
 * 设置 → 通用与访问（壳固定 Tab）。
 *
 * 只保留壳真正拥有的 3 个字段：访问令牌、绑定地址、绑定端口。
 * 其余旧设置卡（品牌、服务标签、仓库、资源上报等）已经由各插件设置 Tab 承接。
 *
 * 三条与后端契约相关的规矩：
 * 1. 只提交改动的字段：`PUT /api/console/settings` 是「没给的字段不变」，
 *    令牌留空 = 不改，要清空走专门的「清除令牌」；
 * 2. 监听地址改动要重启后端才生效：`restart_required` 照实提示；
 * 3. 保存后刷新插件快照与鉴权状态：令牌切换会影响后续 `/api/*` 请求是否过门。
 */

const MIN_TOKEN_LEN = 4
const MIN_PORT = 1
const MAX_PORT = 65535
/** 与后端 `LOOPBACK_HOSTS` 同口径：这三个值之外绑定必须有令牌。 */
const LOOPBACK_HOSTS = ['127.0.0.1', 'localhost', '::1']

interface GeneralForm {
  token: string
  bind_host: string
  bind_port: number | ''
}

const settings = ref<ConsoleSettings | null>(null)
/** 服务端已落盘的值：用来算「哪几个字段改了」，也是「刷新」时表单回到的基线。 */
const baseline = ref<ConsoleSettings | null>(null)
const lastError = ref('')
const loading = ref(false)
const saving = ref(false)
const clearing = ref(false)
const restartRequired = ref(false)

const form = reactive<GeneralForm>({
  token: '',
  bind_host: '',
  bind_port: '',
})

function applySettings(next: ConsoleSettings): void {
  // 兼容过渡期聚合门面少返回某些键（例如未装服务插件时只有壳 3 键）：按缺省值兜底，不因读回包崩表单。
  const host = typeof next?.bind_host === 'string' ? next.bind_host : ''
  const port =
    typeof next?.bind_port === 'number' && Number.isFinite(next.bind_port) ? next.bind_port : 0
  const safe: ConsoleSettings = {
    ...next,
    token_set: Boolean(next?.token_set),
    token_hint: typeof next?.token_hint === 'string' ? next.token_hint : '',
    bind_host: host,
    bind_port: port,
    loopback_only: Boolean(next?.loopback_only),
  }
  settings.value = safe
  baseline.value = { ...safe }
  // 令牌是写-only 的：后端只回掩码，输入框永远从空开始（留空 = 不改）。
  form.token = ''
  form.bind_host = host
  form.bind_port = port || ''
}

async function load(): Promise<void> {
  loading.value = true
  try {
    applySettings(await fetchConsoleSettings())
    lastError.value = ''
  } catch (error) {
    lastError.value = describeError(error)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  void load()
})

/** 表单里的令牌为空时，服务端最终「有没有令牌」还取决于它原来有没有。 */
const tokenEffectivelySet = computed(() => Boolean(form.token) || (settings.value?.token_set ?? false))
const bindHostText = computed(() => String(form.bind_host ?? '').trim())

/**
 * 后端唯一的安全规则：绑到 loopback 之外却没有令牌，等于把起停进程、读日志开放给整个局域网。
 * 界面提前说清，但不拦着发请求——规则权威在后端，界面负责原样展示后端原因。
 */
const bindWillReject = computed(
  () => !LOOPBACK_HOSTS.includes(bindHostText.value) && !tokenEffectivelySet.value,
)

const tokenStateText = computed(() => {
  if (!settings.value) return ''
  if (!settings.value.token_set) return '未设置：免鉴权'
  return `已设置（${settings.value.token_hint || ''}）`
})

function buildPatch(base: ConsoleSettings): ConsoleSettingsPatch | string {
  const host = bindHostText.value
  if (!host) return '绑定地址不能为空'
  const port = Number(form.bind_port)
  if (!Number.isInteger(port) || port < MIN_PORT || port > MAX_PORT) {
    return `绑定端口必须在 ${MIN_PORT}~${MAX_PORT} 之间`
  }
  if (form.token && form.token.trim() !== form.token) {
    return '访问令牌首尾不能有空白字符'
  }
  if (form.token && form.token.length < MIN_TOKEN_LEN) {
    return `访问令牌至少 ${MIN_TOKEN_LEN} 位（留空表示不改）`
  }

  const patch: ConsoleSettingsPatch = {}
  if (form.token) patch.token = form.token
  if (host !== base.bind_host) patch.bind_host = host
  if (port !== base.bind_port) patch.bind_port = port
  return patch
}

/**
 * 保存后刷新鉴权状态：设了令牌后当前浏览器可能没有对应令牌，清掉令牌后则恢复免鉴权。
 * 这里只同步 `apiStatus.unauthorized`，真正拉登录遮罩由 Shell 的监听器负责。
 */
async function refreshAuthStatus(): Promise<void> {
  try {
    const status = await request<{ required: boolean }>('/api/auth/status')
    if (!status.required) {
      apiStatus.unauthorized = false
    } else if (!getToken()) {
      apiStatus.unauthorized = true
    }
  } catch {
    // 鉴权状态刷新失败不覆盖本次保存结果，后续请求会再次收敛。
  }
}

async function onSave(): Promise<void> {
  const base = baseline.value
  if (!base) return

  const built = buildPatch(base)
  if (typeof built === 'string') {
    ElMessage.warning(built)
    return
  }
  if (Object.keys(built).length === 0) {
    ElMessage.info('没有需要保存的改动')
    return
  }

  saving.value = true
  try {
    const next: ConsoleSettingsSaved = await updateConsoleSettings(built)
    applySettings(next)
    restartRequired.value = Boolean(next.restart_required)
    if ('token' in built) {
      // 令牌改变后让当前浏览器立刻使用新令牌（或清掉旧令牌），避免下一次请求自己把自己锁在门外。
      setToken(built.token ?? '')
      apiStatus.unauthorized = false
    }
    notifyPluginsChanged()
    await refreshAuthStatus()
    ElMessage.success('已保存控制台设置')
    if (next.restart_required) {
      ElMessage.warning('监听地址已保存，需重启后端进程才生效')
    }
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    saving.value = false
  }
}

async function onClearToken(): Promise<void> {
  const risky = settings.value?.loopback_only ? '' : '当前绑定地址不是本机回环，清除后这个服务对局域网敞开。'
  try {
    await ElMessageBox.confirm(
      `清除访问令牌后本控制台恢复免鉴权：能打开这个页面的人都能起停进程、结束端口、读日志。${risky}`,
      '清除访问令牌',
      { type: 'warning', confirmButtonText: '清除令牌', cancelButtonText: '取消' },
    )
  } catch {
    return
  }

  clearing.value = true
  try {
    const next = await updateConsoleSettings({ token: '' })
    applySettings(next)
    restartRequired.value = Boolean(next.restart_required)
    setToken('')
    apiStatus.unauthorized = false
    notifyPluginsChanged()
    await refreshAuthStatus()
    ElMessage.success('已清除访问令牌，控制台恢复免鉴权')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    clearing.value = false
  }
}
</script>

<template>
  <div class="stack general-tab">
    <div v-if="lastError" class="finding bad">
      <Icon name="alert" :size="14" />最近一次读取失败：{{ lastError }}
    </div>

    <div v-if="!settings" class="empty">
      {{ lastError ? '读不到控制台设置：看上面的失败原因。' : '正在读取控制台设置…' }}
    </div>

    <Card v-else title="访问与监听" note="令牌立即生效；监听地址要重启后端进程才生效">
      <div class="form-row">
        <label class="field">
          <span class="field-label">
            访问令牌
            <em class="dim">{{ tokenStateText }}</em>
          </span>
          <input
            v-model="form.token"
            class="input"
            type="password"
            autocomplete="new-password"
            aria-label="访问令牌"
            :placeholder="settings.token_set ? '已设置，留空表示不改' : '留空表示免鉴权'"
          />
          <span class="field-hint">至少 {{ MIN_TOKEN_LEN }} 位；留空 = 不改，要作废用右边的「清除令牌」</span>
        </label>
        <div class="field">
          <span class="field-label">清除令牌</span>
          <button
            v-if="settings.token_set"
            class="btn btn-danger"
            type="button"
            :disabled="saving || clearing"
            @click="onClearToken"
          >
            <Icon name="x" :size="14" />清除令牌
          </button>
          <span v-else class="field-hint">当前没有令牌，无需清除</span>
          <span class="field-hint">清除即恢复免鉴权：能打开本页的人都能操作本机服务与插件</span>
        </div>
      </div>

      <div class="form-row">
        <label class="field">
          <span class="field-label">绑定地址</span>
          <input
            v-model="form.bind_host"
            class="input"
            type="text"
            aria-label="绑定地址"
            placeholder="127.0.0.1"
          />
          <span class="field-hint">127.0.0.1 / localhost / ::1 只听本机；0.0.0.0 表示所有网卡</span>
        </label>
        <label class="field">
          <span class="field-label">绑定端口</span>
          <input
            v-model.number="form.bind_port"
            class="input"
            type="number"
            :min="MIN_PORT"
            :max="MAX_PORT"
            step="1"
            aria-label="绑定端口"
          />
          <span class="field-hint">{{ MIN_PORT }}~{{ MAX_PORT }}；改完后端要重启一次</span>
        </label>
      </div>

      <p class="set-warn" :class="{ 'is-risky': bindWillReject }">
        <Icon :name="bindWillReject ? 'alert' : 'info'" :size="14" />
        <span v-if="bindWillReject">
          绑定到 {{ bindHostText || '（空地址）' }} 却没有访问令牌：后端会拒绝保存。先设一个令牌，或绑回
          127.0.0.1。
        </span>
        <span v-else>
          绑定地址不是 127.0.0.1 / localhost / ::1 时必须有访问令牌，否则后端拒绝保存——否则整个局域网都能操作本机服务与插件。
        </span>
      </p>
      <p class="set-note">
        后端当前判定：{{ settings.loopback_only ? '只听本机（回环地址）' : '非回环绑定，已要求令牌' }}；当前监听
        <span class="mono">{{ settings.bind_host }}:{{ settings.bind_port }}</span>
      </p>

      <p v-if="restartRequired" class="set-warn" role="status">
        <Icon name="info" :size="14" />
        <span>监听地址已保存，需重启后端进程才生效。</span>
      </p>

      <div class="set-actions">
        <button class="btn btn-primary" type="button" :disabled="saving" @click="onSave">
          <Icon name="check" :size="14" />{{ saving ? '保存中…' : '保存' }}
        </button>
        <button class="btn" type="button" :disabled="saving || loading" @click="load">
          <Icon name="refresh" :size="14" />{{ loading ? '读取中…' : '刷新' }}
        </button>
        <span class="field-hint">保存只提交改动过的字段；令牌留空表示不改</span>
      </div>
    </Card>
  </div>
</template>
