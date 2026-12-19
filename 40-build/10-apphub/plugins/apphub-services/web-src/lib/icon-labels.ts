/**
 * 内置图标的中文名。
 *
 * 键必须与 `web/shared/icons.json` 里的键逐一对应：那份文件是控制台唯一的图标源，
 * 这里是它面向运维的译名表。下拉框只列译名，值仍然是英文键——两边对得上才不会出现
 * 「界面写着芯片、存下去是 chip、换个页面又变回 chip」这种断层。
 *
 * 只放译名与顺序，不放 SVG：图标路径一律从 `icons.json` 走 `Icon.vue` 渲染。
 */

/** 键 → 中文名。顺序即下拉框顺序：常用的排前面（芯片/节点/统计是条目最常配的三个）。 */
export const ICON_LABELS: Record<string, string> = {
  chip: '芯片',
  nodes: '节点集群',
  bars: '统计柱',
  list: '列表',
  graph: '曲线',
  cpu: '处理器',
  users: '用户',
  folder: '文件夹',
  layers: '层叠',
  play: '播放',
  pulse: '脉冲',
  shield: '防护',
  lock: '锁',
  gear: '齿轮',
  clock: '时钟',
  disc: '圆盘',
  search: '搜索',
  wifi: '无线',
  info: '信息',
  upload: '上传',
  download: '下载',
  refresh: '刷新',
  eye: '显示',
  filter: '筛选',
  alert: '警告',
  logout: '登出',
  menu: '菜单',
}

/** 下拉框的选项：全部内置图标名（键），显示时过一遍 `iconLabel`。 */
export const ICON_CHOICES = Object.keys(ICON_LABELS)

/**
 * 下拉框里「自定义图片」那一项的值。
 *
 * 用一个不可能与图标键撞车的字符串：图标键都是小写单词，没有下划线包裹的形式。
 */
export const ICON_CUSTOM = '__custom__'

/** 图标键 → 中文名；不认识的键原样回显，免得用户存过的旧值在界面上凭空消失。 */
export function iconLabel(name: string): string {
  return ICON_LABELS[name] ?? name
}

/** 这个值是不是内置图标键（下拉框能直接选中的那一类）。 */
export function isBuiltinIcon(name: string): boolean {
  return Boolean(name) && name in ICON_LABELS
}
