import { describe, expect, it } from 'vitest'
import { personChangeLabel, personChangeSource, personChangeValue } from './orgChange'

describe('组织人员变更文案', () => {
  it('入职、调岗、职位和离职各有可读名称', () => {
    expect(personChangeLabel('join', 'status')).toBe('入职')
    expect(personChangeLabel('dept', 'dept')).toBe('部门')
    expect(personChangeLabel('profile', 'title')).toBe('职位')
    expect(personChangeLabel('leave', 'status')).toBe('离职')
  })

  it('在职离职译成中文，来源能识别同步和事件', () => {
    expect(personChangeValue('status', 'active')).toBe('在职')
    expect(personChangeValue('dept', '工程部')).toBe('工程部')
    expect(personChangeValue('title', null)).toBe('—')
    expect(personChangeSource('user_modify_org')).toBe('资料变更事件')
    expect(personChangeSource('absent_in_full_sync')).toBe('全量同步未出现')
    expect(personChangeSource('absent_in_schedule')).toBe('定时同步未出现')
    expect(personChangeSource('个人原因')).toBe('个人原因')
  })
})
