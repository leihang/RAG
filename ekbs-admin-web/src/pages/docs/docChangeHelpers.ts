/** 文档入库/修改记录的展示文案。 */
import type { DocumentChangeItem } from '@/api/types'
import { formatTime } from '@/utils/format'

const STATUS_LABEL: Record<string, string> = {
  published: '发布',
  offline: '下线',
  deleted: '删除',
  pending: '待处理',
  parsing: '解析中',
  review: '待复核',
  indexing: '索引中',
  chunked: '已分块',
  failed: '失败',
}

const TYPE_LABEL: Record<string, string> = {
  status: '状态',
  metadata: '元数据',
  level: '密级',
  dept: '可见部门',
  acl_grant: '授权',
  acl_revoke: '收回授权',
}

export function formatChangeType(changeType: string | undefined | null): string {
  const key = String(changeType || '')
  return TYPE_LABEL[key] || key || '变更'
}

export function formatChangeSummary(change: DocumentChangeItem | null | undefined): string {
  if (!change) return '—'
  const when = formatTime(change.created_at)
  const kind = formatChangeType(change.change_type)
  if (change.change_type === 'status') {
    const to = STATUS_LABEL[String(change.new_value || '')] || String(change.new_value || '')
    return `${to || kind} · ${when}`
  }
  return `${kind} · ${when}`
}

export function formatChangeDetail(change: DocumentChangeItem): string {
  const kind = formatChangeType(change.change_type)
  if (change.change_type === 'status') {
    const from = STATUS_LABEL[String(change.old_value || '')] || String(change.old_value || '—')
    const to = STATUS_LABEL[String(change.new_value || '')] || String(change.new_value || '—')
    return `${kind}：${from} → ${to}`
  }
  if (change.field) {
    return `${kind}（${change.field}）`
  }
  return kind
}
