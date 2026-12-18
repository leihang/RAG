/**
 * 概览看板的**响应整形纯函数**（无 React 依赖，便于单测）。
 *
 * 为什么需要这一层：`src/api/types.ts` 的 `Overview` 与实际后端报文不一致
 * （`ekbs/api/admin.py::dashboard_overview` 是权威口径）：
 *
 * | 字段 | `types.ts` 声明 | 后端实际返回 |
 * |---|---|---|
 * | `documents` | `number` | `{published, failed, pending}` |
 * | `shards` | `number` | `{active, vectors}` |
 * | `active_alerts` | `number` | `AlertHit[]`（`{metric,kind,value,threshold,comparison,severity,window_seconds,samples,description}`） |
 * | `recent_alert_events` | `Record<string, unknown>[]` | 同（`{event_id,event_type,severity,detail,created_at}`） |
 * | `metrics` | `Record<string, number>` | `{name: value}`（来自 `ekbs_metric` 最新值） |
 *
 * 共享层 `types.ts` 不允许在本任务里改，所以页面按**运行时形状**解析：
 * 数字就按数字用，对象就取对象里的字段，取不到就不显示 —— 不造假数据。
 */

/** 只保留可 JSON 序列化的叶子值，避免把 live 对象塞进表格行。 */
export function toRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  return value as Record<string, unknown>
}

/** 严格取数字：`null`/`undefined`/`NaN`/非数字类型一律返回 null（页面显示 `-`）。 */
export function numberOf(value: unknown): number | null {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null
  if (typeof value === 'string' && value.trim() !== '') {
    const n = Number(value)
    return Number.isFinite(n) ? n : null
  }
  return null
}

/** 从对象里按 key 取数字；对象不是对象就返回 null。 */
export function numberAt(value: unknown, key: string): number | null {
  const record = toRecord(value)
  return record ? numberOf(record[key]) : null
}

/** 字符串叶子值；其它类型返回 null。 */
export function stringOf(value: unknown): string | null {
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return null
}

/** 字符串数组（用于 `dept_chain` / `visible_shards` / `warnings`）。 */
export function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value.map((item) => stringOf(item)).filter((item): item is string => item !== null)
}

/** `Record<string, number>` 的健壮解析（`metrics`、`timings_ms`）。 */
export function numberRecord(value: unknown): Record<string, number> {
  const record = toRecord(value)
  if (!record) return {}
  const out: Record<string, number> = {}
  for (const [key, raw] of Object.entries(record)) {
    const n = numberOf(raw)
    if (n !== null) out[key] = n
  }
  return out
}

/** 把 unknown 数组压成「只有叶子的对象数组」，非对象项直接丢掉。 */
export function recordList(value: unknown): Record<string, unknown>[] {
  if (!Array.isArray(value)) return []
  const rows: Record<string, unknown>[] = []
  for (const item of value) {
    const record = toRecord(item)
    if (record) rows.push(record)
  }
  return rows
}

/** 列表端点兼容：`{items:[…]}` 或裸数组，两种都认（`/system/alert-rules` 两种都可能）。 */
export function itemsOf(value: unknown): Record<string, unknown>[] {
  if (Array.isArray(value)) return recordList(value)
  const record = toRecord(value)
  if (record && 'items' in record) return recordList(record.items)
  return []
}

export interface OverviewNumbers {
  qaTotal: number | null
  refusedTotal: number | null
  /** 后端给的比例（0–1）；缺失时由 refused/qa 现算，两者都没有则为 null。 */
  refusalRate: number | null
  documents: number | null
  documentsPublished: number | null
  documentsFailed: number | null
  documentsPending: number | null
  shards: number | null
  shardVectors: number | null
  diskUsedPct: number | null
  /** ``data_dir`` 目录树实际体积（字节），与 ``disk_used_pct``（整卷水位）分离。 */
  dataDirBytes: number | null
  metrics: Record<string, number>
  activeAlerts: number | null
  /** `active_alerts` 是数组口径时，这里保留逐条命中（用于明细表）。 */
  activeAlertRows: Record<string, unknown>[]
  recentAlertEvents: Record<string, unknown>[]
}

export interface QaWindowLatency {
  wallAvg: number | null
  wallP50: number | null
  wallP95: number | null
  retrieveAvg: number | null
  rerankAvg: number | null
  generateAvg: number | null
  ttftAvg: number | null
  ttftP95: number | null
}

export interface QaWindowNumbers {
  since: string | null
  until: string | null
  turns: number | null
  users: number | null
  sessions: number | null
  refused: number | null
  answered: number | null
  refusalRate: number | null
  citedTurns: number | null
  citeRate: number | null
  latency: QaWindowLatency
  promptAvg: number | null
  completionAvg: number | null
  byChannel: { channel: string; turns: number; refused: number }[]
  byDay: { day: string; turns: number; refused: number; wallAvg: number | null }[]
  topUsers: { userId: number; nick: string | null; deptName: string | null; turns: number; refused: number }[]
  topDocs: { docId: number; title: string; turns: number; cites: number }[]
  excludedChannels: string[]
}

const CHANNEL_CN: Record<string, string> = {
  dingtalk: '钉钉',
  dingtalk_robot: '钉钉机器人',
  dingtalk_h5: '钉钉 H5',
  web: '管理台',
  api: 'API',
  playground: '检索控制台',
  unknown: '未标渠道',
}

export function channelCn(channel: unknown): string {
  const key = stringOf(channel)
  if (key == null || !key) return '未标渠道'
  return CHANNEL_CN[key] ?? key
}

/** 区间问答统计。旧后端没有 ``qa_window`` 时返回 null，页面不补零。 */
export function readQaWindow(raw: unknown): QaWindowNumbers | null {
  const root = toRecord(raw)
  const record = root && 'qa_window' in root ? toRecord(root.qa_window) : toRecord(raw)
  if (!record || !('turns' in record)) return null
  const latency = toRecord(record.latency) ?? {}
  const tokens = toRecord(record.tokens) ?? {}
  return {
    since: stringOf(record.since),
    until: stringOf(record.until),
    turns: numberOf(record.turns),
    users: numberOf(record.users),
    sessions: numberOf(record.sessions),
    refused: numberOf(record.refused),
    answered: numberOf(record.answered),
    refusalRate: numberOf(record.refusal_rate),
    citedTurns: numberOf(record.cited_turns),
    citeRate: numberOf(record.cite_rate),
    latency: {
      wallAvg: numberOf(latency.wall_avg),
      wallP50: numberOf(latency.wall_p50),
      wallP95: numberOf(latency.wall_p95),
      retrieveAvg: numberOf(latency.retrieve_avg),
      rerankAvg: numberOf(latency.rerank_avg),
      generateAvg: numberOf(latency.generate_avg),
      ttftAvg: numberOf(latency.ttft_avg),
      ttftP95: numberOf(latency.ttft_p95),
    },
    promptAvg: numberOf(tokens.prompt_avg),
    completionAvg: numberOf(tokens.completion_avg),
    byChannel: recordList(record.by_channel).map((row) => ({
      channel: stringOf(row.channel) ?? 'unknown',
      turns: numberOf(row.turns) ?? 0,
      refused: numberOf(row.refused) ?? 0,
    })),
    byDay: recordList(record.by_day).map((row) => ({
      day: stringOf(row.day) ?? '',
      turns: numberOf(row.turns) ?? 0,
      refused: numberOf(row.refused) ?? 0,
      wallAvg: numberOf(row.wall_avg),
    })),
    topUsers: recordList(record.top_users).map((row) => ({
      userId: numberOf(row.user_id) ?? 0,
      nick: stringOf(row.nick),
      deptName: stringOf(row.dept_name),
      turns: numberOf(row.turns) ?? 0,
      refused: numberOf(row.refused) ?? 0,
    })),
    topDocs: recordList(record.top_docs).map((row) => ({
      docId: numberOf(row.doc_id) ?? 0,
      title: stringOf(row.title) ?? `文档 #${numberOf(row.doc_id) ?? 0}`,
      turns: numberOf(row.turns) ?? 0,
      cites: numberOf(row.cites) ?? 0,
    })),
    excludedChannels: stringList(record.excluded_channels),
  }
}

/**
 * 概览接口的运行时整形。
 *
 * `documents` / `shards` / `active_alerts` 三种口径都兼容：
 * 后端给数字就用数字，给 `{published,failed,pending}` / `{active,vectors}` / 数组就展开。
 */
export function readOverview(raw: unknown): OverviewNumbers {
  const record = toRecord(raw) ?? {}

  const qaTotal = numberOf(record.qa_total)
  const refusedTotal = numberOf(record.refused_total)
  const explicitRate = numberOf(record.refusal_rate)
  // 后端 qa_total=0 时 refusal_rate 给 0.0；这里不额外发明口径，只在缺失时按 refused/qa 现算
  const refusalRate =
    explicitRate ?? (qaTotal && qaTotal > 0 ? (refusedTotal ?? 0) / qaTotal : null)

  const documentsDirect = numberOf(record.documents)
  const shardsDirect = numberOf(record.shards)
  const activeAlertsRaw = record.active_alerts
  const activeAlertsDirect = numberOf(activeAlertsRaw)
  const activeAlertRows = recordList(activeAlertsRaw)

  return {
    qaTotal,
    refusedTotal,
    refusalRate,
    documents: documentsDirect ?? numberAt(record.documents, 'published'),
    documentsPublished: numberAt(record.documents, 'published'),
    documentsFailed: numberAt(record.documents, 'failed'),
    documentsPending: numberAt(record.documents, 'pending'),
    shards: shardsDirect ?? numberAt(record.shards, 'active'),
    shardVectors: numberAt(record.shards, 'vectors'),
    diskUsedPct: numberOf(record.disk_used_pct),
    dataDirBytes: numberOf(record.data_dir_bytes),
    metrics: numberRecord(record.metrics),
    activeAlerts: activeAlertsDirect ?? (Array.isArray(activeAlertsRaw) ? activeAlertRows.length : null),
    activeAlertRows,
    recentAlertEvents: recordList(record.recent_alert_events),
  }
}

export type DiskLevel = 'normal' | 'warning' | 'danger'

/**
 * 磁盘水位分级（方案 05 §4.2「存储占用」：超 80% 标黄、超 90% 标红）。
 * 入参是后端 `disk_used_pct` 的口径：**百分数**（如 `37.5` 表示 37.5%）。
 */
export function diskLevel(pct: number | null | undefined): DiskLevel {
  if (pct == null || !Number.isFinite(pct)) return 'normal'
  if (pct >= 90) return 'danger'
  if (pct >= 80) return 'warning'
  return 'normal'
}

/** 磁盘占用展示文案；缺失显示 `-`。 */
export function diskPercentText(pct: number | null | undefined, digits = 1): string {
  if (pct == null || !Number.isFinite(pct)) return '-'
  return `${pct.toFixed(digits)}%`
}

/** 百分比与计数、字节等指标量纲不同，不混入运行指标排序。 */
const METRICS_CHART_EXCLUDE = new Set(['disk_used_pct'])

/** `metrics` → 运行指标清单数据（按值降序）。 */
export function metricsToBars(metrics: Record<string, number>): { name: string; value: number }[] {
  return Object.entries(metrics)
    .filter(([name]) => !METRICS_CHART_EXCLUDE.has(name))
    .map(([name, value]) => ({ name: metricCn(name), value }))
    .sort((a, b) => b.value - a.value)
}

/** 告警严重度 → Ant Design 色值（`P1/P2/P3` 与 `high/medium/low` 两种口径都出现）。 */
export function severityColor(severity: unknown): string {
  const key = String(severity ?? '').toLowerCase()
  if (key === 'p1' || key === 'high' || key === 'critical') return 'red'
  if (key === 'p2' || key === 'medium' || key === 'warning') return 'orange'
  if (key === 'p3' || key === 'low') return 'blue'
  return 'default'
}

/** 告警严重度中文（不做映射时回落到原值）。 */
export function severityText(severity: unknown): string {
  const raw = stringOf(severity)
  if (raw == null) return '-'
  const key = raw.toLowerCase()
  const map: Record<string, string> = {
    p1: 'P1 严重',
    p2: 'P2 警告',
    p3: 'P3 提示',
    high: '高',
    medium: '中',
    low: '低',
  }
  return map[key] ?? raw
}

/** 最近告警事件 `detail` 是 JSON 字符串，尽量取一句人话（不解析整对象）。 */
const DETAIL_KEY_CN: Record<string, string> = {
  metric: '指标',
  value: '当前值',
  threshold: '阈值',
  comparison: '比较',
  severity: '级别',
  rule: '规则',
  kind: '类型',
  window_seconds: '统计窗口秒',
  samples: '采样数',
  samples_count: '采样数',
  doc_id: '文档编号',
  doc_title: '文档',
  user_id: '用户编号',
  count: '数量',
  error: '错误',
  reason: '原因',
};

/** 已知指标名 → 中文（2026-11-10：管理台不该出现 ekbs_xxx 这种内部代号）。 */
const METRIC_CN: Record<string, string> = {
  ekbs_quality_degraded: '质量劣化',
  ekbs_quality_refusal_rate: '拒答率',
  ekbs_dingtalk_message_received_total: '钉钉消息接收量',
  ekbs_dingtalk_message_processed_total: '钉钉消息处理量',
  ekbs_dingtalk_stream_connected: '钉钉连接状态',
  ekbs_dingtalk_send_fail_rate: '发送失败率',
  disk_used_pct: '数据盘使用率',
  data_dir_bytes: '本库数据体积',
  published_docs: '已入库文档',
  faiss_vectors: '向量总数',
  faiss_shards: '分片数',
  cache_rows: '缓存条数',
  quality_sentinel_samples: '质量哨兵采样数',
  quality_support_rate: '支撑率',
  quality_refusal_rate: '拒答率',
  ekbs_quality_sentinel_samples: '质量哨兵采样数',
  ekbs_quality_support_rate: '支撑率',
  // 问答 / 检索
  ekbs_qa_total: '问答总量',
  ekbs_retrieval_latency_seconds: '检索延迟',
  ekbs_c5_denied_total: 'C5 权限拦截',
  qa_count: '问答次数',
  miss_count: '未命中次数',
  p95_latency_ms: 'P95 延迟',
  retrieval_p95_ms: '检索 P95',
  // 存活与库维护
  worker_heartbeat: 'Worker 心跳',
  scheduler_heartbeat: 'Scheduler 心跳',
  db_freelist_pct: '数据库空闲页占比',
  // 钉钉链路（告警规则表展示用）
  ekbs_dingtalk_first_token_seconds: '首字延迟',
  ekbs_dingtalk_card_send_total: '卡片发送失败率',
  ekbs_dingtalk_card_streaming_total: '单卡片流式更新',
  ekbs_dingtalk_ratelimit_hit_total: '限流命中',
  ekbs_dingtalk_token_refresh_failed_total: 'token 刷新失败',
  ekbs_dingtalk_token_expire_seconds: 'token 剩余有效期',
  ekbs_dingtalk_auth_login_total: '免登失败率',
  ekbs_dingtalk_auth_replay_total: '防重放拦截',
  ekbs_dingtalk_idempotent_hit_total: '重复消息拦截',
  ekbs_dingtalk_org_sync_duration_seconds: '全量同步耗时',
  ekbs_dingtalk_org_sync_failed_total: '组织同步失败',
  ekbs_dingtalk_perm_revoke_lag_seconds: '权限回收滞后',
  ekbs_dingtalk_reconnect_total: '重连次数',
  ekbs_dingtalk_message_failed_total: '消息处理失败数',
  ekbs_dingtalk_message_latency_seconds: '消息处理延迟',
};

function detailValueCn(value: unknown): string {
  const text = stringOf(value)
  if (text == null) return typeof value === 'string' ? value : '-'
  if (METRIC_CN[text]) return METRIC_CN[text]
  // 类型/级别/比较符也转中文（2026-11-10）
  const kind = kindCn(text)
  if (kind !== text) return kind
  if (text === '>=' || text === '>' || text === '<=' || text === '<' || text === '==') {
    return cmpCn(text)
  }
  if (/^[Pp][0-3]$/.test(text)) return severityText(text)
  if (text === 'true') return '是'
  if (text === 'false') return '否'
  return text
}

/** 指标名 → 中文（未收录的回退原名）。直方图快照会带 `_p95` / `_count` 后缀。 */
export function metricCn(name: unknown): string {
  const key = stringOf(name)
  if (key == null) return '-'
  if (METRIC_CN[key]) return METRIC_CN[key]
  if (key.endsWith('_p95')) {
    const base = METRIC_CN[key.slice(0, -4)]
    if (base) return `${base} P95`
  }
  if (key.endsWith('_count')) {
    const base = METRIC_CN[key.slice(0, -6)]
    if (base) return `${base} 次数`
  }
  return key
}

/** 告警规则类型 → 中文。 */
const KIND_CN: Record<string, string> = {
  gauge: '仪表量',
  sum_window: '计数窗口',
  rate_window: '速率窗口',
  p95_window: 'P95 窗口',
  growth_window: '增长窗口',
};

export function kindCn(kind: unknown): string {
  const key = stringOf(kind)
  if (key == null) return '-'
  return KIND_CN[key] ?? key
}

/** 告警事件类型 → 中文。 */
const EVENT_TYPE_CN: Record<string, string> = {
  metric_alert: '指标告警',
  alert_fired: '告警触发',
  alert_recovered: '告警恢复',
};

export function eventTypeCn(t: unknown): string {
  const key = stringOf(t)
  if (key == null) return '-'
  return EVENT_TYPE_CN[key] ?? key
}

/** 比较符 → 中文。 */
export function cmpCn(cmp: unknown): string {
  const key = stringOf(cmp)
  if (key == null) return ''
  const map: Record<string, string> = {
    '>': '超过',
    '>=': '达到',
    '<': '低于',
    '<=': '不高于',
    '==': '等于',
  }
  return map[key] ?? key
}

export function alertDetailText(detail: unknown, maxLength = 160): string {
  const raw = stringOf(detail)
  if (raw == null) return '-'
  if (raw.startsWith('{') || raw.startsWith('[')) {
    try {
      const parsed: unknown = JSON.parse(raw)
      const record = toRecord(parsed)
      if (record) {
        const parts = Object.entries(record)
          .slice(0, 6)
          .map(
            ([key, value]) =>
              `${DETAIL_KEY_CN[key] ?? key}=${detailValueCn(value)}`,
          )
        return truncate(parts.join(' '), maxLength)
      }
    } catch {
      // 不是合法 JSON 就按纯文本展示（后端有的是纯文本 detail）
    }
  }
  return truncate(raw, maxLength)
}

function truncate(text: string, maxLength: number): string {
  return text.length > maxLength ? `${text.slice(0, maxLength)}…` : text
}
