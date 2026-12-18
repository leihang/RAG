/**
 * 问答日志 `/logs/qa`：右侧始终是用户问答列表。点一条只选中，不离开列表。
 * 左侧选这个用户的每一轮，检索详情在左下方单独滚动。
 *
 * 关键字和拒答仍只过滤当前页（列表接口只有 user_id / channel / since）。
 */
import { useEffect, useMemo, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  Alert,
  Button,
  DatePicker,
  Empty,
  Input,
  Pagination,
  Result,
  Select,
  Skeleton,
  Space,
  Tag,
} from 'antd'
import { WarningOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import { getQaSession, listQaSessions } from '@/api/log'
import { ApiError } from '@/api/client'
import EmptyState from '@/components/EmptyState'
import PageHeader from '@/components/PageHeader'
import { formatMs, formatTime } from '@/utils/format'
import QaTurnItem from './QaTurnItem'
import {
  DEFAULT_PAGE_SIZE,
  PAGE_SIZE_OPTIONS,
  QA_KEYWORD_UNSUPPORTED_NOTE,
  QUESTION_UNKNOWN_TEXT,
  buildQaTurns,
  matchQaKeyword,
  questionTextOf,
  refusedLabelOf,
  refusedStateOf,
  sessionDetailErrorText,
  textOrDash,
  turnRefusedOf,
  userLabelOf,
  type QaSessionRaw,
  type QaSessionRow,
} from './qaLogHelpers'

interface Filters {
  userId: string
  channel: string
  since: string
  keyword: string
  refused: string
}

const EMPTY_FILTERS: Filters = { userId: '', channel: '', since: '', keyword: '', refused: '' }

const CHANNELS = [
  { value: 'dingtalk_robot', label: '钉钉机器人' },
  { value: 'dingtalk_h5', label: '钉钉 H5' },
  { value: 'web', label: '管理台' },
  { value: 'api', label: 'API' },
]

function refusedColor(state: string): string {
  if (state === 'yes') return 'red'
  if (state === 'partial') return 'orange'
  if (state === 'no') return 'green'
  return 'default'
}

export default function QaSessionList() {
  const { sessionId = '' } = useParams<{ sessionId: string }>()
  const navigate = useNavigate()
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE)
  const [draft, setDraft] = useState<Filters>(EMPTY_FILTERS)
  const [applied, setApplied] = useState<Filters>(EMPTY_FILTERS)
  const [openTurn, setOpenTurn] = useState<number | null>(null)

  const listQuery = useQuery({
    queryKey: ['qa-sessions', page, pageSize, applied.userId, applied.channel, applied.since],
    queryFn: async () => {
      const userId = applied.userId.trim()
      const res = (await listQaSessions({
        limit: pageSize,
        offset: (page - 1) * pageSize,
        user_id: userId ? Number(userId) : undefined,
        channel: applied.channel || undefined,
        since: applied.since || undefined,
      } as { limit?: number; offset?: number; user_id?: number; channel?: string; since?: string })) as unknown as {
        items?: QaSessionRow[]
        total?: number
      }
      return { items: res.items ?? [], total: res.total ?? (res.items?.length ?? 0) }
    },
  })

  const rows = useMemo(() => {
    let items = listQuery.data?.items ?? []
    if (applied.refused) items = items.filter((row) => refusedStateOf(row) === applied.refused)
    if (applied.keyword.trim()) items = items.filter((row) => matchQaKeyword(row, applied.keyword))
    return items
  }, [listQuery.data?.items, applied.keyword, applied.refused])

  const detailQuery = useQuery({
    queryKey: ['qa-session', sessionId],
    queryFn: async () => (await getQaSession(sessionId)) as unknown as QaSessionRaw & { user?: unknown },
    enabled: Boolean(sessionId),
    retry: false,
  })

  const turns = useMemo(
    () => buildQaTurns(detailQuery.data?.messages, detailQuery.data?.citations),
    [detailQuery.data],
  )
  const orderedTurns = useMemo(
    () => [...turns].sort((a, b) => (b.turn ?? 0) - (a.turn ?? 0) || (b.messageId ?? 0) - (a.messageId ?? 0)),
    [turns],
  )
  const activeTurn = orderedTurns.find((turn) => (turn.messageId ?? turn.turn ?? 0) === openTurn) ?? null

  useEffect(() => {
    if (!orderedTurns.length) return
    setOpenTurn((current) => {
      if (current != null && orderedTurns.some((turn) => (turn.messageId ?? turn.turn ?? 0) === current)) {
        return current
      }
      const first = orderedTurns[0]
      return first.messageId ?? first.turn ?? 0
    })
  }, [orderedTurns])
  const localFiltering = Boolean(applied.keyword.trim() || applied.refused)

  const apply = () => {
    setPage(1)
    setApplied(draft)
  }

  return (
    <div className="ekbs-qa-page">
      <PageHeader
        eyebrow="AUDIT & OBSERVABILITY"
        title="问答日志"
        description="右侧是用户问答列表，点一条就停在列表上。左侧选择这个人的每一轮，检索详情在左下方单独滚动。"
      />
      <Space wrap>
        <Input
          allowClear
          placeholder="用户 id"
          style={{ width: 120 }}
          value={draft.userId}
          onChange={(event) => setDraft((prev) => ({ ...prev, userId: event.target.value }))}
        />
        <Select
          allowClear
          placeholder="渠道"
          style={{ width: 140 }}
          options={CHANNELS}
          value={draft.channel || undefined}
          onChange={(value) => setDraft((prev) => ({ ...prev, channel: value ?? '' }))}
        />
        <DatePicker
          placeholder="开始日期"
          value={draft.since ? dayjs(draft.since) : null}
          onChange={(value) =>
            setDraft((prev) => ({ ...prev, since: value ? value.format('YYYY-MM-DD') : '' }))
          }
        />
        <Input
          allowClear
          placeholder="当前页关键字"
          style={{ width: 180 }}
          value={draft.keyword}
          onChange={(event) => setDraft((prev) => ({ ...prev, keyword: event.target.value }))}
        />
        <Select
          allowClear
          placeholder="是否拒答"
          style={{ width: 130 }}
          value={draft.refused || undefined}
          options={[
            { value: 'yes', label: '拒答' },
            { value: 'partial', label: '部分拒答' },
            { value: 'no', label: '已作答' },
          ]}
          onChange={(value) => setDraft((prev) => ({ ...prev, refused: value ?? '' }))}
        />
        <Button type="primary" onClick={apply}>
          查询
        </Button>
        <Button
          onClick={() => {
            setDraft(EMPTY_FILTERS)
            setApplied(EMPTY_FILTERS)
            setPage(1)
          }}
        >
          重置
        </Button>
      </Space>
      {localFiltering ? (
        <Alert type="info" showIcon message={QA_KEYWORD_UNSUPPORTED_NOTE} />
      ) : null}

      <div className="ekbs-qa-split">
        <section className="ekbs-qa-detail" aria-label="子问答与详情">
          {!sessionId ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="先在右侧选择一条用户问答，再从左侧选择其中一轮" />
          ) : detailQuery.isError ? (
            <Result
              status={(detailQuery.error as ApiError)?.status === 404 ? '404' : 'error'}
              title={sessionDetailErrorText(
                (detailQuery.error as ApiError)?.status,
                (detailQuery.error as ApiError)?.message ?? '',
              )}
              subTitle={`会话 id：${sessionId}`}
            />
          ) : (
          <>
          <div className="ekbs-qa-picks">
            {detailQuery.isLoading ? <Skeleton active paragraph={{ rows: 4 }} style={{ padding: 16 }} /> : null}
            {detailQuery.data && orderedTurns.length === 0 ? (
              <EmptyState description="该会话还没有问答" />
            ) : null}
            {orderedTurns.map((turn) => {
              const key = turn.messageId ?? turn.turn ?? 0
              const open = openTurn === key
              const refused = turnRefusedOf(turn)
              return (
                <button
                  key={key}
                  type="button"
                  className={`ekbs-qa-turn-hit${open ? ' is-open' : ''}`}
                  onClick={() => setOpenTurn(key)}
                >
                  <div className="ekbs-qa-item-top">
                    <strong>第 {textOrDash(turn.turn)} 轮 · {turn.question || '（无问题文本）'}</strong>
                    {refused ? (
                      <Tag color="red" icon={<WarningOutlined />}>拒答</Tag>
                    ) : (
                      <Tag color="green">已作答</Tag>
                    )}
                  </div>
                  <div className="ekbs-qa-item-meta">
                    <span>{formatTime(turn.createdAt)}</span>
                  </div>
                </button>
              )
            })}
          </div>
          <div className="ekbs-qa-trace">
            {activeTurn ? (
              <QaTurnItem turn={activeTurn} />
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="选择上方一轮后，这里显示检索详情" />
            )}
          </div>
          </>
          )}
        </section>

        <aside className="ekbs-qa-side" aria-label="用户问答列表">
        <div className="ekbs-qa-list">
          {listQuery.isLoading ? <Skeleton active paragraph={{ rows: 6 }} style={{ padding: 16 }} /> : null}
          {listQuery.isError ? (
            <Alert type="error" showIcon message="用户问答列表加载失败" style={{ margin: 12 }} />
          ) : null}
          {!listQuery.isLoading && rows.length === 0 ? (
            <EmptyState description="还没有问答日志，等机器人产生问答后这里会自动出现记录" />
          ) : null}
          {rows.map((row) => {
            const id = String(row.session_id ?? '')
            const state = refusedStateOf(row)
            const question = questionTextOf(row)
            const active = id === sessionId
            return (
              <button
                key={id}
                type="button"
                className={`ekbs-qa-item${active ? ' is-active' : ''}`}
                onClick={() => {
                  if (!id || id === sessionId) return
                  navigate(`/logs/qa/${encodeURIComponent(id)}`)
                }}
              >
                <div className="ekbs-qa-item-top">
                  <strong>{userLabelOf(row)}</strong>
                  <Tag color={refusedColor(state)}>{refusedLabelOf(row)}</Tag>
                </div>
                <div className="ekbs-qa-item-q">{question || QUESTION_UNKNOWN_TEXT}</div>
                <div className="ekbs-qa-item-meta">
                  <span>{formatTime(row.ended_at ?? row.started_at)}</span>
                  {row.last_total_ms != null ? <span>{formatMs(Number(row.last_total_ms))}</span> : null}
                  {row.channel ? <span>{row.channel}</span> : null}
                </div>
              </button>
            )
          })}
          <div className="ekbs-qa-pager">
            <Pagination
              size="small"
              current={page}
              pageSize={pageSize}
              total={listQuery.data?.total ?? 0}
              showSizeChanger
              pageSizeOptions={PAGE_SIZE_OPTIONS}
              onChange={(next, size) => {
                setPage(next)
                setPageSize(size)
              }}
            />
          </div>
        </div>
        </aside>
      </div>
    </div>
  )
}
