<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ApiError, Icon, PageHead, StatusPill, describeError } from '@apphub/sdk'
import { CODE_PORT_OWNER_MISMATCH, killPort, type PortRow } from './api/services'
import { refreshCatalog, startPolling, state, stopPolling } from './store/console'

onMounted(() => {
  // 与「服务」屏共用同一份 store 与定时器（startPolling 幂等）。
  startPolling()
  if (state.loading) void refreshCatalog()
})

onBeforeUnmount(() => {
  stopPolling()
})

const keyword = ref('')
const onlyDeclared = ref(false)
/** 正在结束的端口行（`端口-PID`）：同一行在途时按钮禁用，避免连点下发两次强杀。 */
const killing = ref('')

/* ------------------------------------------------------------ 排序 */

type SortKey = 'port' | 'address' | 'process_name' | 'pid' | 'owner'
type SortDir = 'asc' | 'desc'

/**
 * 默认按端口升序。
 *
 * 端口表的读法是「按端口号找那个占着的家伙」，所以缺省视图必须是端口有序；
 * 三态的「回到默认」也回到这里，而不是回到「当前列升序」——否则在同一列点两下就
 * 只能在升／降之间翻，回不到起点。
 */
const DEFAULT_SORT_KEY: SortKey = 'port'
const DEFAULT_SORT_DIR: SortDir = 'asc'

const sortKey = ref<SortKey>(DEFAULT_SORT_KEY)
const sortDir = ref<SortDir>(DEFAULT_SORT_DIR)

/**
 * 表头三态：升序 → 降序 → 回到默认（端口升序）。
 *
 * 换一列点则从该列升序开始——「先升后降」是表格的通用预期，跳到别的列还沿用上一列的
 * 降序会让人以为自己点错了。
 */
function cycleSort(key: SortKey): void {
  if (sortKey.value !== key) {
    sortKey.value = key
    sortDir.value = 'asc'
    return
  }
  if (sortDir.value === 'asc') {
    sortDir.value = 'desc'
    return
  }
  sortKey.value = DEFAULT_SORT_KEY
  sortDir.value = DEFAULT_SORT_DIR
}

/** 表头的 `aria-sort`：只有当前排序列给 ascending/descending，其余 none。 */
function ariaSort(key: SortKey): 'ascending' | 'descending' | 'none' {
  if (sortKey.value !== key) return 'none'
  return sortDir.value === 'asc' ? 'ascending' : 'descending'
}

/** 箭头只在当前排序列出现；向下箭头表示降序，向上表示升序（CSS 里转 180°）。 */
function arrowOf(key: SortKey): 'asc' | 'desc' | '' {
  if (sortKey.value !== key) return ''
  return sortDir.value
}

/* ------------------------------------------------------------ 筛选 + 排序 */

function matches(row: PortRow, query: string): boolean {
  if (onlyDeclared.value && !row.declared) return false
  if (!query) return true
  return (
    (row.port === null ? '' : String(row.port)).includes(query) ||
    (row.process_name || '').toLowerCase().includes(query) ||
    (row.address || '').toLowerCase().includes(query) ||
    (row.owner || '').toLowerCase().includes(query) ||
    // 无端口行的可读线索只有「启动方式」：搜「桌面壳」要能找到它。
    (row.mode_label || '').toLowerCase().includes(query)
  )
}

/** 排序键值：数字列给数字，文本列给小写文本（找「Chrome」不该被大小写绊住）。 */
function sortValue(row: PortRow, key: SortKey): number | string {
  // 无端口行没有端口号：给 0 让 `isBlank` 把它排到最后，而不是排到「端口 0」的位置。
  if (key === 'port') return row.port ?? 0
  if (key === 'pid') return row.pid
  return String(row[key] ?? '').toLowerCase()
}

/** 空值：没有进程名 / PID 未知（Unix 非 root 会给 0）/ 清单外没有来源条目 / 无端口行。 */
function isBlank(value: number | string): boolean {
  return value === '' || value === 0
}

function compareRows(left: PortRow, right: PortRow): number {
  const a = sortValue(left, sortKey.value)
  const b = sortValue(right, sortKey.value)
  // 空值恒排最后：升序时也不让「—」占榜首，否则一排没名字的行会把有信息的行挤下去。
  if (isBlank(a) !== isBlank(b)) return isBlank(a) ? 1 : -1
  const sign = sortDir.value === 'asc' ? 1 : -1
  if (typeof a === 'number' && typeof b === 'number' && a !== b) return (a - b) * sign
  const text = String(a).localeCompare(String(b), 'zh-Hans-CN')
  if (text !== 0) return text * sign
  // 同键（SO_REUSEADDR 双绑定会出现同端口多行）用端口 + PID 兜底，行序不随刷新抖。
  return ((left.port ?? 0) - (right.port ?? 0) || left.pid - right.pid) * sign
}

/**
 * 筛选在本地做而不是每敲一个字发一次请求：端口表是整机监听快照，最多几十行。
 * **排序作用在筛选结果之上**（先筛后排），否则「只显示清单内 + 按进程名排」会把
 * 清单外的行也排进来。
 */
const rows = computed(() => {
  const query = keyword.value.trim().toLowerCase()
  return state.ports.filter((row) => matches(row, query)).sort(compareRows)
})

const declaredCount = computed(() => state.ports.filter((row) => row.declared).length)
/** 无端口行：受管条目在跑、但它声明的端口一个都没在听。 */
const portlessRows = computed(() => state.ports.filter((row) => row.port === null))
/** 真正有端口的行数：行数统计不能把无端口那几行算进「监听」。 */
const listeningCount = computed(() => state.ports.length - portlessRows.value.length)

/** 无端口行的 PID 说明：它没有端口可核对，结束它只能走服务页的「停止」。 */
const PORTLESS_TITLE =
  '这个条目在跑，但没有端口可核对（桌面壳这类启动方式本来就不监听）——要停请到「服务」页点停止'

function portTitle(row: PortRow): string {
  if (row.port === null) return PORTLESS_TITLE
  return row.multi ? '同一端口有多个监听者（SO_REUSEADDR 双绑定），逐条列出' : ''
}

/* ------------------------------------------------------------ 渲染细节 */

/**
 * 监听地址列只显示地址本身。
 *
 * 后端在 Windows 上给的就是纯地址（`0.0.0.0` / `::`），但 Unix 侧的解析或别处若给成
 * `0.0.0.0:5085`，地址列再带一遍端口就让「按地址排序」被端口号污染，也不好看。
 */
function addressOnly(row: PortRow): string {
  const raw = String(row.address || '').trim()
  if (!raw) return ''
  if (row.port === null) return raw
  const suffix = `:${row.port}`
  return raw.endsWith(suffix) ? raw.slice(0, -suffix.length) : raw
}

/** 进程名读不到：后端给空串或 `Unknown`（受限会话/受保护进程），不是「名字就叫 Unknown」。 */
function hasProcessName(row: PortRow): boolean {
  return Boolean(row.process_name) && row.process_name !== 'Unknown'
}

const PROCESS_UNKNOWN_TITLE =
  '读不到进程名：多为权限不足（非管理员 / 非 root）或受保护进程，名字与路径不可查；端口与 PID 仍然可信'

const PROCESS_UNKNOWN_HINT =
  '进程名一列出现「—」是权限不足或受保护进程（名字与路径不可查），端口与 PID 仍可信'

/**
 * 来源标签的鼠标说明：同一列里四档来源长得不一样，只靠颜色区分不够，
 * 要说清「这个名字是怎么来的」，否则「Windows 远程桌面」会被当成某个受管条目。
 */
const SOURCE_TITLE: Record<PortRow['source'], string> = {
  service: '受管条目声明的端口：能在这个控制台里起停它',
  label: '按「端口来源标签」规则认出来的名字；规则可在「设置 → 端口来源标签」里改',
  process: '端口号认不出，但按「是谁在跑」认出来了；规则可在「设置 → 进程名标签」里改',
  other: '既不在受管清单里，也没命中端口来源标签或进程名标签',
}

function sourceTitle(row: PortRow): string {
  return SOURCE_TITLE[row.source] ?? ''
}

function rowKey(row: PortRow): string {
  return `${row.port ?? 'noport'}-${row.pid}`
}

/* ------------------------------------------------------------ 结束进程 */

/**
 * 二次确认：强杀不可撤销，且清单内条目可能被值守重新拉起。
 *
 * 两句都必须说明白——只写「确定结束吗」会让人以为它跟「停止」一样温和，
 * 而漏掉「值守可能拉起」会让人以为杀完就永久停了。
 */
async function confirmKill(row: PortRow): Promise<boolean> {
  const who = hasProcessName(row) ? row.process_name : '进程名未知'
  const managed = row.declared
    ? `该端口属于受管条目「${row.owner || '已声明'}」：条目开着值守时，下一轮会把它重新拉起，杀完不等于永久停。`
    : ''
  const text =
    `将对 PID ${row.pid}（${who}）执行强制结束，连同它的整棵子进程树。` +
    `强杀不可撤销，进程里未保存的数据会丢。${managed}`
  try {
    await ElMessageBox.confirm(text, '结束进程', {
      type: 'warning',
      confirmButtonText: '强制结束',
      cancelButtonText: '取消',
    })
    return true
  } catch {
    return false
  }
}

async function onKill(row: PortRow): Promise<void> {
  const port = row.port
  // 无端口行不提供「结束」：后端要用「该 PID 当时确实是该端口的监听者」来挡误杀，
  // 没有端口就无从校验，等于放一个「按 PID 强杀任意进程」的按钮出来。
  if (port === null) return
  if (!row.pid || killing.value) return
  if (!(await confirmKill(row))) return
  killing.value = rowKey(row)
  try {
    const result = await killPort(row.pid, port)
    if (result.killed) {
      ElMessage.success(`已结束 PID ${result.pid}（${result.process_name || '进程名未知'}），端口 ${result.port} 已释放`)
    } else {
      // 后端下发了但没生效（受保护进程、权限不足）：不谎报成功。
      ElMessage.warning(`PID ${result.pid} 仍在运行或端口 ${result.port} 未释放，请刷新确认`)
    }
  } catch (error) {
    // 6011 是「列表过期了」（进程已退 / PID 被复用），换个说法并顺手重扫，别让人对着旧行反复点。
    if (error instanceof ApiError && error.code === CODE_PORT_OWNER_MISMATCH) {
      ElMessage.warning(describeError(error))
    } else {
      ElMessage.error(describeError(error))
    }
  } finally {
    killing.value = ''
    // 无论成败都重扫：杀了就少一行，杀不动至少端口/进程名可能已经变了。
    await refreshCatalog()
  }
}
</script>

<template>
  <div class="page">
    <PageHead
      title="进程"
      :sub="`整机监听 ${listeningCount} 个端口，其中清单声明 ${declaredCount} 个；${
        portlessRows.length
          ? `另有 ${portlessRows.length} 个受管进程在跑但不监听端口`
          : '受管进程都有端口在听'
      }，清单外的占用也照列，排障用`"
    >
      <template #actions>
        <button class="btn" type="button" :disabled="state.refreshing" @click="refreshCatalog">
          <Icon name="refresh" :size="14" />重新扫描
        </button>
      </template>
    </PageHead>

    <div v-if="state.lastError" class="finding bad">
      <Icon name="alert" :size="14" />最近一次读取失败：{{ state.lastError }}
    </div>

    <div class="toolbar">
      <input
        v-model="keyword"
        class="input port-filter"
        type="search"
        placeholder="按端口 / 进程名 / 监听地址 / 来源条目 / 启动方式筛选"
        aria-label="筛选端口"
      />
      <span class="filter-switch">
        <el-switch v-model="onlyDeclared" />
        <span>只显示清单内</span>
      </span>
      <span class="count-note">{{ rows.length }} / {{ state.ports.length }}</span>
    </div>

    <div class="ports-scroll">
      <table class="table table-bare ports-table">
        <thead>
          <tr>
            <th class="num" style="width: 8%" :aria-sort="ariaSort('port')">
              <button class="ports-sort" type="button" @click="cycleSort('port')">
                端口<span v-if="arrowOf('port')" class="ports-sort-arrow" :class="`is-${arrowOf('port')}`">
                  <Icon name="chevronDown" :size="11" />
                </span>
              </button>
            </th>
            <th :aria-sort="ariaSort('process_name')">
              <button class="ports-sort" type="button" @click="cycleSort('process_name')">
                进程名<span
                  v-if="arrowOf('process_name')"
                  class="ports-sort-arrow"
                  :class="`is-${arrowOf('process_name')}`"
                >
                  <Icon name="chevronDown" :size="11" />
                </span>
              </button>
            </th>
            <th class="num" style="width: 9%" :aria-sort="ariaSort('pid')">
              <button class="ports-sort" type="button" @click="cycleSort('pid')">
                PID<span v-if="arrowOf('pid')" class="ports-sort-arrow" :class="`is-${arrowOf('pid')}`">
                  <Icon name="chevronDown" :size="11" />
                </span>
              </button>
            </th>
            <th style="width: 19%" :aria-sort="ariaSort('address')">
              <button class="ports-sort" type="button" @click="cycleSort('address')">
                监听地址<span
                  v-if="arrowOf('address')"
                  class="ports-sort-arrow"
                  :class="`is-${arrowOf('address')}`"
                >
                  <Icon name="chevronDown" :size="11" />
                </span>
              </button>
            </th>
            <th style="width: 34%" :aria-sort="ariaSort('owner')">
              <button class="ports-sort" type="button" @click="cycleSort('owner')">
                来源<span
                  v-if="arrowOf('owner')"
                  class="ports-sort-arrow"
                  :class="`is-${arrowOf('owner')}`"
                >
                  <Icon name="chevronDown" :size="11" />
                </span>
              </button>
            </th>
            <th class="ports-ops-head" style="width: 8%" aria-label="操作"></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in rows" :key="rowKey(row)">
            <td class="num mono" :title="portTitle(row)">
              <span v-if="row.port === null" class="dim">无端口</span>
              <template v-else>{{ row.port }}</template>
            </td>
            <td>
              <span v-if="hasProcessName(row)" class="ports-proc">{{ row.process_name }}</span>
              <span v-else class="dim ports-proc-unknown" :title="PROCESS_UNKNOWN_TITLE">—</span>
            </td>
            <td class="num mono" :title="row.pid ? `PID ${row.pid}` : '读不到 PID（非 root 时 ss 不给别人的进程号）'">
              {{ row.pid || '—' }}
            </td>
            <td class="mono dim">{{ addressOnly(row) || '—' }}</td>
            <td>
              <span :title="sourceTitle(row)">
                <StatusPill
                  v-if="row.source === 'service'"
                  tone="normal"
                  :text="row.owner || '已声明'"
                />
                <StatusPill v-else-if="row.source === 'label'" tone="tag" :text="row.owner" />
                <!-- 端口号认不出、但按「是谁在跑」认出来了：换一个色，别和端口规则混。
                     两者都是「这是什么东西」的静态识别，不是状态。 -->
                <StatusPill v-else-if="row.source === 'process'" tone="proc" :text="row.owner" />
                <span v-else class="dim">清单外</span>
              </span>
              <!-- 无端口行才有启动方式：有端口时那一列已经说明是哪个条目了。 -->
              <span v-if="row.port === null && row.mode_label" class="dim ports-mode">
                · {{ row.mode_label }}
              </span>
            </td>
            <td class="ports-ops">
              <button
                class="btn ports-kill"
                type="button"
                :disabled="!row.pid || row.port === null || killing === rowKey(row)"
                :title="
                  row.port === null
                    ? PORTLESS_TITLE
                    : row.pid
                      ? `结束 PID ${row.pid} 及其整棵进程树（强制）`
                      : '读不到 PID，无法按 PID 结束'
                "
                @click="onKill(row)"
              >
                {{ killing === rowKey(row) ? '结束中' : '结束' }}
              </button>
            </td>
          </tr>
          <tr v-if="!rows.length">
            <td colspan="6" class="dim">
              {{ state.ports.length ? '没有符合筛选条件的端口' : '没有扫描到监听端口（后端未连上时也会是空表）' }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <p class="field-hint">
      端口「声明」来自 config/services.yaml 的 modes.ports；绿色是受管条目（能在这里起停），
      蓝色是「端口来源标签」按端口号认出来的常见服务（如 3389 远程桌面），
      琥珀色是「进程名标签」按<strong>是谁在跑</strong>认出来的（如 SunloginClient.exe → 向日葵远程控制），
      灰的是三样都没命中。两种标签都在「设置」里可改、可恢复内置默认。
      「无端口」那几行是**在跑但不监听端口**的受管条目（桌面壳这类启动方式），
      它们没有端口可核对，所以不提供「结束」——要停请到「服务」页点停止。
      清单外的占用可能是别的开发工具留下的残留进程，起停前先在这里核一眼，能省掉「端口冲突 6006」那一轮。{{ PROCESS_UNKNOWN_HINT }}。
    </p>
  </div>
</template>
