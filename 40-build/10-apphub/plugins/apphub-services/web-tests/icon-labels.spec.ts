import { describe, expect, it } from 'vitest'
import ICONS from '@shared/icons.json'
import {
  ICON_CHOICES,
  ICON_CUSTOM,
  ICON_LABELS,
  iconLabel,
  isBuiltinIcon,
} from '../web-src/lib/icon-labels'

/**
 * 内置图标的译名表（附录 A：原 `web/tests/icon-labels.spec.ts` 随服务插件迁入）。
 *
 * 这张表是「下拉框里别再出现 chip / nodes 这种词」的唯一依据：
 * 键必须与 `icons.json` 逐一对应，值必须是中文译名。
 */
const ICON_KEYS = Object.keys(ICONS as Record<string, unknown>).filter((key) => key !== '_meta')

describe('内置图标译名', () => {
  it('译名表里的每个键都真实存在于 icons.json', () => {
    for (const key of Object.keys(ICON_LABELS)) {
      expect(ICON_KEYS, `译名表里的 ${key} 在 icons.json 里不存在`).toContain(key)
    }
  })

  it('下拉里的每一项都能显示成中文，而不是英文键', () => {
    expect(ICON_CHOICES.length).toBeGreaterThan(0)
    for (const key of ICON_CHOICES) {
      const label = iconLabel(key)
      expect(label, `${key} 缺中文译名`).not.toBe(key)
      expect(/[\u4e00-\u9fa5]/.test(label), `${key} 的译名不是中文：${label}`).toBe(true)
    }
  })

  it('译名两两不同：两个键共用一个中文名等于让用户猜', () => {
    const labels = ICON_CHOICES.map(iconLabel)
    expect(new Set(labels).size).toBe(labels.length)
  })

  it('不认识的键原样回显，不会渲染成空白', () => {
    expect(iconLabel('brand-new-icon')).toBe('brand-new-icon')
  })

  it('「自定义图片」那一项不会与任何真实图标键撞车', () => {
    expect(ICON_KEYS).not.toContain(ICON_CUSTOM)
    expect(isBuiltinIcon(ICON_CUSTOM)).toBe(false)
  })

  it('空串不算内置图标：那是「用默认」', () => {
    expect(isBuiltinIcon('')).toBe(false)
  })

  it('认识的键才算内置', () => {
    expect(isBuiltinIcon('chip')).toBe(true)
    expect(isBuiltinIcon('not-an-icon')).toBe(false)
  })
})
