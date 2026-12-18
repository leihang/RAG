/**
 * 代表问句工作台：一文档多问句；增删改 / 验证。
 * 侧栏在「处理流程」；读写走 /docs/recommends 与 /docs/documents/{id}/recommend*。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Button, Input, Modal, Popconfirm, Select, Space, Table, Tag, Typography, message } from 'antd'
import type { ColumnsType, TablePaginationConfig } from 'antd/es/table'
import { Link } from 'react-router-dom'
import Auth from '@/components/Auth'
import EmptyState from '@/components/EmptyState'
import PageHeader from '@/components/PageHeader'
import StatusTag from '@/components/StatusTag'
import {
  deleteDocRecommend,
  generateDocRecommendByDoc,
  getDocRecommend,
  listDocRecommends,
  saveDocRecommend,
  type DocRecommendItem,
  type DocRecommendRow,
} from '@/api/doc'
import { formatTime } from '@/utils/format'

const STATUS_COLOR: Record<string, string> = {
  verified: 'success',
  pending: 'processing',
  rejected: 'error',
}

const STATUS_TEXT: Record<string, string> = {
  verified: '已通过',
  pending: '待验证',
  rejected: '未通过',
}

type StatusFilter = '' | 'verified' | 'pending' | 'rejected' | '__missing__'

const REFUSAL_TEXT: Record<string, string> = {
  doc_not_bound: '未绑定本篇（答案引用的是其他文档）',
  empty_answer: '答案为空',
  answer_text_evidence_missing: '文字证据门禁',
  answer_number_evidence_missing: '数字证据门禁',
  below_threshold: '检索分低于阈值',
  needs_manual_confirm: '需人工确认（证据门禁抖动，请核对下方答案）',
  manual_confirm: '已人工确认',
  not_question_shape: '问句形态不像可点的追问',
}

type VerifySnapshot = {
  answer: string
  refused: boolean
  top_score: number | null
  refusal_reason: string | null
  bound_to_doc: boolean
  citations: { doc_id?: number | null; title?: string | null; rerank_score?: number | null }[]
}

type DraftRow = {
  key: string
  recommend_id?: number
  question: string
  status?: string | null
  rerank_score?: number | null
  verifyResult?: VerifySnapshot | null
}

export default function DocRecommendList() {
  const [rows, setRows] = useState<DocRecommendItem[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const [keyword, setKeyword] = useState('')
  const [keywordInput, setKeywordInput] = useState('')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [editing, setEditing] = useState<DocRecommendItem | null>(null)
  const [drafts, setDrafts] = useState<DraftRow[]>([])
  const [saving, setSaving] = useState(false)
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const searchTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const missing = statusFilter === '__missing__'
      const res = await listDocRecommends({
        status: missing || !statusFilter ? undefined : statusFilter,
        missing: missing || undefined,
        q: keyword.trim() || undefined,
        limit: pageSize,
        offset: (page - 1) * pageSize,
      })
      setRows(res.items ?? [])
      setTotal(res.total ?? 0)
    } catch (err) {
      setRows([])
      setTotal(0)
      message.error(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }, [keyword, statusFilter, page, pageSize])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    return () => {
      if (searchTimer.current) clearTimeout(searchTimer.current)
    }
  }, [])

  const applyKeyword = useCallback((raw: string) => {
    const next = raw.trim()
    setKeyword(next)
    setPage(1)
  }, [])

  const onKeywordChange = (raw: string) => {
    setKeywordInput(raw)
    if (searchTimer.current) clearTimeout(searchTimer.current)
    searchTimer.current = setTimeout(() => applyKeyword(raw), 280)
  }

  const openEdit = async (row: DocRecommendItem) => {
    setEditing(row)
    setDrafts([])
    try {
      const res = await getDocRecommend(row.doc_id)
      const items = res.items ?? []
      if (items.length) {
        setDrafts(
          items.map((it: DocRecommendRow) => ({
            key: `id-${it.recommend_id}`,
            recommend_id: it.recommend_id,
            question: it.question || '',
            status: it.status,
            rerank_score: it.rerank_score,
          })),
        )
      } else if (row.question) {
        setDrafts([
          {
            key: row.recommend_id ? `id-${row.recommend_id}` : 'new-0',
            recommend_id: row.recommend_id ?? undefined,
            question: row.question,
            status: row.status,
            rerank_score: row.rerank_score,
          },
        ])
      } else {
        setDrafts([{ key: `new-${Date.now()}`, question: '' }])
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err))
      setDrafts([{ key: `new-${Date.now()}`, question: row.question || '' }])
    }
  }

  const closeEdit = () => {
    setEditing(null)
    setDrafts([])
  }

  const addDraft = () => {
    setDrafts((prev) => [...prev, { key: `new-${Date.now()}`, question: '' }])
  }

  const removeDraft = async (row: DraftRow) => {
    if (!editing) return
    if (row.recommend_id == null) {
      setDrafts((prev) => (prev.length <= 1 ? prev : prev.filter((d) => d.key !== row.key)))
      return
    }
    setBusyKey(row.key)
    try {
      await deleteDocRecommend(editing.doc_id, row.recommend_id)
      message.success('已删除')
      setDrafts((prev) => {
        const next = prev.filter((d) => d.key !== row.key)
        return next.length ? next : [{ key: `new-${Date.now()}`, question: '' }]
      })
      await load()
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err))
    } finally {
      setBusyKey(null)
    }
  }

  const saveOne = async (
    row: DraftRow,
    opts: { verify?: boolean; confirm?: boolean } = {},
  ) => {
    if (!editing) return
    const question = row.question.trim()
    if (!question) {
      message.warning('代表问句不能为空')
      return
    }
    const verify = !!opts.verify
    const confirm = !!opts.confirm
    setSaving(true)
    setBusyKey(row.key)
    try {
      const res = await saveDocRecommend(editing.doc_id, {
        question,
        verify,
        confirm,
        recommend_id: row.recommend_id ?? null,
      })
      if (confirm) {
        message.success('已人工确认通过，将进入推荐')
      } else if (verify) {
        if (res.verified) {
          message.success(
            `已保存并通过验证（已绑定本篇，rerank ${(res.rerank_score ?? 0).toFixed(2)}）`,
          )
        } else if (res.needs_manual_confirm || res.refusal_reason === 'needs_manual_confirm') {
          message.warning(
            '已绑定本篇，但证据门禁未自动通过；请核对下方答案后点「手动确认通过」',
          )
        } else {
          const why = res.refusal_reason
            ? REFUSAL_TEXT[res.refusal_reason] || res.refusal_reason
            : ''
          message.warning(
            `已保存，但未通过验证${why ? `（${why}）` : ''}，不会进入推荐`,
          )
        }
      } else {
        message.success('已保存为待验证')
      }
      setDrafts((prev) =>
        prev.map((d) =>
          d.key === row.key
            ? {
                ...d,
                recommend_id: res.recommend_id,
                key: `id-${res.recommend_id}`,
                status: res.status,
                rerank_score: res.rerank_score,
                question: res.question,
                verifyResult: verify
                  ? {
                      answer: res.answer || '',
                      refused: !!res.refused,
                      top_score: res.top_score ?? res.rerank_score ?? null,
                      refusal_reason: res.refusal_reason ?? null,
                      bound_to_doc: !!res.bound_to_doc,
                      citations: res.citations ?? [],
                    }
                  : confirm
                    ? {
                        ...(d.verifyResult || {
                          answer: '',
                          refused: false,
                          top_score: null,
                          bound_to_doc: true,
                          citations: [],
                        }),
                        refusal_reason: 'manual_confirm',
                      }
                    : d.verifyResult,
              }
            : d,
        ),
      )
      await load()
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err))
    } finally {
      setSaving(false)
      setBusyKey(null)
    }
  }

  const generateRow = async (row: DocRecommendItem, count = 1) => {
    setBusyKey(`doc-${row.doc_id}`)
    try {
      const res = await generateDocRecommendByDoc(row.doc_id, { count })
      const n = res.count ?? res.items?.length ?? 1
      message.success(n > 1 ? `已一键生成 ${n} 条问句，请检查后逐条验证` : '已新增一条生成问句，请检查后验证')
      await openEdit(row)
      await load()
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err))
    } finally {
      setBusyKey(null)
    }
  }

  const columns: ColumnsType<DocRecommendItem> = [
    {
      title: '文档',
      dataIndex: 'title',
      ellipsis: true,
      width: 280,
      render: (_, r) => <Link to={`/docs/${r.doc_id}`}>{r.title}</Link>,
    },
    {
      title: '代表问句',
      key: 'questions',
      render: (_, r) => {
        const qs = r.items?.length
          ? r.items
          : r.question
            ? [{ question: r.question, status: r.status, rerank_score: r.rerank_score }]
            : []
        if (!qs.length) {
          return <Typography.Text type="secondary">（尚未填写）</Typography.Text>
        }
        return (
          <Space direction="vertical" size={4} style={{ width: '100%' }}>
            <Typography.Text type="secondary">{qs.length} 条</Typography.Text>
            {qs.slice(0, 3).map((it, i) => (
              <div key={`${r.doc_id}-${i}`}>
                <Typography.Text ellipsis style={{ maxWidth: 420 }}>
                  {i + 1}. {it.question}
                </Typography.Text>
                {it.status ? (
                  <Tag
                    color={STATUS_COLOR[it.status] || 'default'}
                    style={{ marginLeft: 8 }}
                  >
                    {STATUS_TEXT[it.status] || it.status}
                  </Tag>
                ) : null}
              </div>
            ))}
            {qs.length > 3 ? (
              <Typography.Text type="secondary">…还有 {qs.length - 3} 条，点「管理」查看</Typography.Text>
            ) : null}
          </Space>
        )
      },
    },
    {
      title: '汇总状态',
      dataIndex: 'status',
      width: 100,
      render: (_, r) =>
        r.status ? (
          <Tag color={STATUS_COLOR[r.status] || 'default'}>
            {STATUS_TEXT[r.status] || r.status}
          </Tag>
        ) : (
          <Tag>缺失</Tag>
        ),
    },
    {
      title: '文档状态',
      dataIndex: 'doc_status',
      width: 100,
      render: (_, r) => (r.doc_status ? <StatusTag status={r.doc_status} /> : '—'),
    },
    {
      title: '更新时间',
      dataIndex: 'updated_at',
      width: 160,
      render: (_, r) => formatTime(r.updated_at),
    },
    {
      title: '操作',
      key: 'actions',
      width: 88,
      fixed: 'right',
      render: (_, r) => (
        <Auth code="doc:document:update">
          <Button type="link" size="small" onClick={() => void openEdit(r)}>
            管理
          </Button>
        </Auth>
      ),
    },
  ]

  const onTableChange = (pagination: TablePaginationConfig) => {
    setPage(pagination.current || 1)
    setPageSize(pagination.pageSize || 20)
  }

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <PageHeader
        eyebrow="WORKBENCH"
        title="代表问句"
        description="一文档可配置多条代表问；验证通过后才会进入钉钉「接着问 / 试试问」。"
      />
      <Space wrap>
        <Input.Search
          allowClear
          value={keywordInput}
          placeholder="边输入边搜：文档标题或问句"
          style={{ width: 320 }}
          onChange={(e) => onKeywordChange(e.target.value)}
          onSearch={(v) => {
            if (searchTimer.current) clearTimeout(searchTimer.current)
            setKeywordInput(v)
            applyKeyword(v)
          }}
          onClear={() => {
            if (searchTimer.current) clearTimeout(searchTimer.current)
            setKeywordInput('')
            applyKeyword('')
          }}
        />
        <Select
          style={{ width: 180 }}
          value={statusFilter || undefined}
          allowClear
          placeholder="问句状态"
          options={[
            { value: 'verified', label: '已通过' },
            { value: 'pending', label: '待验证' },
            { value: 'rejected', label: '未通过' },
            { value: '__missing__', label: '仅缺失（已发布未配）' },
          ]}
          onChange={(v) => {
            setStatusFilter((v as StatusFilter) || '')
            setPage(1)
          }}
        />
        <Button onClick={() => void load()}>刷新</Button>
        <Typography.Text type="secondary">共 {total} 篇文档</Typography.Text>
      </Space>
      <Table<DocRecommendItem>
        rowKey={(r) => `d-${r.doc_id}`}
        loading={loading}
        columns={columns}
        dataSource={rows}
        scroll={{ x: 1100 }}
        locale={{
          emptyText: <EmptyState description="暂无可见文档" />,
        }}
        pagination={{
          current: page,
          pageSize,
          total,
          showSizeChanger: true,
          showTotal: (t) => `共 ${t} 篇文档`,
        }}
        onChange={onTableChange}
      />

      <Modal
        title={editing ? `管理代表问句 · #${editing.doc_id}` : '管理代表问句'}
        open={!!editing}
        onCancel={closeEdit}
        destroyOnClose
        width={720}
        footer={
          <Space wrap>
            <Button onClick={closeEdit}>关闭</Button>
            <Auth code="doc:document:update">
              <Button type="dashed" onClick={addDraft}>
                增加问句
              </Button>
            </Auth>
            <Auth code="doc:document:update">
              <Button
                loading={!!editing && busyKey === `doc-${editing.doc_id}`}
                onClick={() => editing && void generateRow(editing, 3)}
              >
                一键生成3条
              </Button>
            </Auth>
          </Space>
        }
      >
        {editing ? (
          <Space direction="vertical" size={16} style={{ width: '100%' }}>
            <Typography.Text type="secondary">{editing.title}</Typography.Text>
            {drafts.map((d, idx) => (
              <Space
                key={d.key}
                direction="vertical"
                size={8}
                style={{
                  width: '100%',
                  padding: 12,
                  border: '1px solid var(--ant-color-border-secondary, #f0f0f0)',
                  borderRadius: 8,
                }}
              >
                <Space wrap style={{ width: '100%', justifyContent: 'space-between' }}>
                  <Typography.Text strong>问句 {idx + 1}</Typography.Text>
                  <Space size={4}>
                    {d.status ? (
                      <Tag color={STATUS_COLOR[d.status] || 'default'}>
                        {STATUS_TEXT[d.status] || d.status}
                      </Tag>
                    ) : null}
                    {d.rerank_score != null ? (
                      <Typography.Text type="secondary">
                        rerank {Number(d.rerank_score).toFixed(2)}
                      </Typography.Text>
                    ) : null}
                  </Space>
                </Space>
                <Input.TextArea
                  value={d.question}
                  onChange={(e) =>
                    setDrafts((prev) =>
                      prev.map((x) =>
                        x.key === d.key ? { ...x, question: e.target.value } : x,
                      ),
                    )
                  }
                  rows={3}
                  placeholder="请输入能靠知识库回答的口语化问题"
                  maxLength={200}
                  showCount
                />
                <Space wrap>
                  <Auth code="doc:document:update">
                    <Button
                      size="small"
                      loading={saving && busyKey === d.key}
                      onClick={() => void saveOne(d, {})}
                    >
                      保存
                    </Button>
                  </Auth>
                  <Auth code="doc:document:update">
                    <Button
                      size="small"
                      type="primary"
                      loading={saving && busyKey === d.key}
                      disabled={editing.doc_status !== 'published'}
                      onClick={() => void saveOne(d, { verify: true })}
                    >
                      保存并验证
                    </Button>
                  </Auth>
                  <Auth code="doc:document:update">
                    <Popconfirm
                      title="确认将该问句标为已通过并进入推荐？"
                      description="请先核对验证答案；人工确认不会重新跑问答。"
                      okText="确认通过"
                      cancelText="取消"
                      disabled={
                        editing.doc_status !== 'published' || !d.question.trim()
                      }
                      onConfirm={() => void saveOne(d, { confirm: true })}
                    >
                      <Button
                        size="small"
                        loading={saving && busyKey === d.key}
                        disabled={
                          editing.doc_status !== 'published' || !d.question.trim()
                        }
                      >
                        手动确认通过
                      </Button>
                    </Popconfirm>
                  </Auth>
                  <Auth code="doc:document:update">
                    <Button
                      size="small"
                      danger
                      loading={busyKey === d.key}
                      disabled={drafts.length <= 1 && !d.recommend_id}
                      onClick={() => void removeDraft(d)}
                    >
                      删除
                    </Button>
                  </Auth>
                </Space>
                {d.verifyResult ? (
                  <div
                    style={{
                      background: 'var(--ant-color-fill-quaternary, #fafafa)',
                      borderRadius: 6,
                      padding: 10,
                    }}
                  >
                    <Typography.Text strong>验证答案检查</Typography.Text>
                    <div style={{ marginTop: 4 }}>
                      <Space size={8} wrap>
                        <Tag color={d.verifyResult.bound_to_doc ? 'success' : 'error'}>
                          {d.verifyResult.bound_to_doc ? '已绑定本篇' : '未绑定本篇'}
                        </Tag>
                        <Typography.Text type="secondary">
                          top_score{' '}
                          {d.verifyResult.top_score != null
                            ? Number(d.verifyResult.top_score).toFixed(3)
                            : '—'}
                          {d.verifyResult.refusal_reason
                            ? ` · ${REFUSAL_TEXT[d.verifyResult.refusal_reason] || d.verifyResult.refusal_reason}`
                            : ''}
                          {d.verifyResult.refused ? ' · 问答侧拒答' : ''}
                        </Typography.Text>
                      </Space>
                    </div>
                    <Typography.Paragraph
                      style={{ marginTop: 8, marginBottom: 8, whiteSpace: 'pre-wrap' }}
                      ellipsis={{ rows: 8, expandable: true, symbol: '展开' }}
                    >
                      {d.verifyResult.answer?.trim() || '（无答案正文）'}
                    </Typography.Paragraph>
                    {d.verifyResult.citations.length ? (
                      <Typography.Text type="secondary">
                        引用：
                        {d.verifyResult.citations
                          .map((c) => {
                            const score =
                              c.rerank_score != null ? Number(c.rerank_score).toFixed(2) : '?'
                            return `#${c.doc_id ?? '?'} ${c.title || ''}(${score})`
                          })
                          .join('；')}
                      </Typography.Text>
                    ) : null}
                  </div>
                ) : null}
              </Space>
            ))}
            <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
              验证走真实问答路径，引用须命中本篇；证据门禁抖动时不会自动通过，请核对答案后点「手动确认通过」。
            </Typography.Paragraph>
          </Space>
        ) : null}
      </Modal>
    </Space>
  )
}
