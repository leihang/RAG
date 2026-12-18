import { describe, expect, it } from 'vitest'
import { formatChangeDetail, formatChangeSummary, formatChangeType } from './docChangeHelpers'

describe('docChangeHelpers', () => {
  it('maps change types', () => {
    expect(formatChangeType('status')).toBe('状态')
    expect(formatChangeType('metadata')).toBe('元数据')
  })

  it('summarizes latest change', () => {
    const text = formatChangeSummary({
      change_id: 1,
      change_type: 'status',
      new_value: 'published',
      created_at: '2026-12-11 14:20:00',
    })
    expect(text).toContain('发布')
    expect(formatChangeSummary(null)).toBe('—')
  })

  it('details status transition', () => {
    expect(
      formatChangeDetail({
        change_id: 2,
        change_type: 'status',
        old_value: 'offline',
        new_value: 'published',
      }),
    ).toBe('状态：下线 → 发布')
  })
})
