/** 组织同步人员变更的展示文案。手机号、邮箱不在记录里。 */

const CHANGE_LABEL: Record<string, string> = {
  join: '入职',
  leave: '离职',
  reactivate: '复职',
  profile: '资料',
  dept: '调岗',
}

const FIELD_LABEL: Record<string, string> = {
  status: '状态',
  nick: '姓名',
  title: '职位',
  job_number: '工号',
  dept: '部门',
}

const STATUS_LABEL: Record<string, string> = {
  active: '在职',
  left: '离职',
  disabled: '停用',
}

const SOURCE_LABEL: Record<string, string> = {
  full: '全量同步',
  schedule: '定时同步',
  user_add_org: '入职事件',
  user_modify_org: '资料变更事件',
  user_active_org: '激活事件',
  user_leave_org: '离职事件',
  absent_in_full_sync: '全量同步未出现',
  absent_in_schedule: '定时同步未出现',
  leave: '离职记录',
}

export function personChangeLabel(changeType: string, field: string): string {
  if (field === 'dept') return '部门'
  if (field === 'status') return CHANGE_LABEL[changeType] ?? '状态'
  return FIELD_LABEL[field] ?? changeType
}

export function personChangeValue(field: string, value: string | null | undefined): string {
  if (!value) return '—'
  if (field === 'status') return STATUS_LABEL[value] ?? value
  return value
}

export function personChangeSource(reason: string | null | undefined): string {
  const text = (reason ?? '').trim()
  if (!text) return '—'
  return SOURCE_LABEL[text] ?? text
}
