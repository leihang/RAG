/**
 * 检索调试台（方案 05 §4.7）。
 *
 * 这是权限与质量的红线所在（§1.5 把「检索调试台」列为自研 6 之一）：
 * 逐分片稠密召回 / 稀疏召回 / RRF / rerank / 父块扩展的全过程都能看到，
 * 参数覆盖**不改全局配置**（后端把 override 放在请求作用域内，并发安全）。
 * 权限模拟是唯一允许越权读取的入口，仅 `rag:playground:simulate` 可见（§3.4 约束 3）。
 *
 * 多轮：页面在 sessionStorage 里持有 `conversation_id`，连续提问走查询改写 + 会话上下文；
 * 「新会话」会换一个 id（不调 clear API，避免误清正式会话）。
 */
import { useEffect, useState } from 'react'
import {
  Alert, Button, Card, Collapse, Descriptions, Form, Input, InputNumber, Radio, Select, Space, Switch, Table, Tag, Typography, message,
} from 'antd'
import { NodeIndexOutlined, PlusOutlined, SendOutlined } from '@ant-design/icons'
import PageHeader from '@/components/PageHeader'
import ChunkPeekDrawer from '@/components/ChunkPeekDrawer'
import ClearanceTag from '@/components/ClearanceTag'
import PipelineMonitor from './PipelineMonitor'
import { usePermission } from '@/hooks/usePermission'
import { listDocuments } from '@/api/doc'
import { fetchDiscoveryCatalog, type DiscoveryCatalog } from '@/api/discovery'
import { personalOwnerText } from '@/utils/personalKb'
import { searchDocumentChunks } from '@/api/parse'
import type { ChunkNode, DocumentItem } from '@/api/types'
import { listUsers } from '@/api/iam'
import {
  debugQuery,
  debugShards,
  debugSimulate,
  type DebugQueryBody,
  type DebugQueryResp,
  type SimulateResp,
} from '@/api/rag'

interface ShardInfo {
  user_id: number
  clearance: number
  dept_chain: string[]
  visible_shards: string[]
  acl_allow_shards: string[]
  acl_deny_shards: string[]
  matched_dept_codes: string[]
  registered_shards: string[]
  warnings: string[]
}

const CONV_KEY = 'ekbs:playground:conversation_id'

function newConversationId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `pg-${crypto.randomUUID()}`
  }
  return `pg-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

function loadOrCreateConversationId(): string {
  try {
    const existing = sessionStorage.getItem(CONV_KEY)
    if (existing) return existing
  } catch {
    /* private mode */
  }
  const id = newConversationId()
  try {
    sessionStorage.setItem(CONV_KEY, id)
  } catch {
    /* ignore */
  }
  return id
}

/** 最近一次问答结果：持久化到 sessionStorage，刷新页面不丢（否则用户以为"历史没了"）。 */
const RESULT_KEY = 'ekbs:playground:last_result'

function loadLastResult(): DebugQueryResp | null {
  try {
    const raw = sessionStorage.getItem(RESULT_KEY)
    return raw ? (JSON.parse(raw) as DebugQueryResp) : null
  } catch {
    return null
  }
}

function saveLastResult(result: DebugQueryResp | null): void {
  try {
    if (result) sessionStorage.setItem(RESULT_KEY, JSON.stringify(result))
    else sessionStorage.removeItem(RESULT_KEY)
  } catch {
    /* private mode */
  }
}

export default function Playground() {
  const [form] = Form.useForm()
  const [docSearchForm] = Form.useForm()
  // 身份：当前登录身份（默认）| 模拟用户（仅 super_admin）。与「检索并生成」并列选择。
  const identity: string = Form.useWatch('identity', form) ?? 'self'
  const { has } = usePermission()
  // 权限模拟是唯一越权读取入口（§3.4 约束 3）：仅 super_admin 的 `rag:playground:simulate`
  const canSimulate = has('rag:playground:simulate')
  const [result, setResult] = useState<DebugQueryResp | null>(loadLastResult)
  const [shards, setShards] = useState<ShardInfo | null>(null)
  const [loading, setLoading] = useState(false)
  const [conversationId, setConversationId] = useState(loadOrCreateConversationId)
  const [peekChunkId, setPeekChunkId] = useState<number | null>(null)
  const [docOptions, setDocOptions] = useState<DocumentItem[]>([])
  const [docHits, setDocHits] = useState<ChunkNode[]>([])
  const [docSearchLoading, setDocSearchLoading] = useState(false)
  const [catalog, setCatalog] = useState<DiscoveryCatalog | null>(null)
  const [simUsers, setSimUsers] = useState<{ value: number; label: string }[]>([])
  // 最近一次若为「模拟问答」，元信息直接从 result 派生（刷新后也能恢复）
  const simInfo =
    result && 'simulated_user' in result ? (result as SimulateResp) : null

  useEffect(() => {
    void listDocuments({ limit: 100 })
      .then((page) => setDocOptions(page.items ?? []))
      .catch(() => { /* 无权限时文档块检索仍可手填 doc_id */ })
    // 管理台要看全量可见清单；后端 catalog 上限 100，与文档块下拉对齐。
    void fetchDiscoveryCatalog({ doc_limit: 100, suggestion_limit: 5 })
      .then((body) => setCatalog(body))
      .catch(() => { /* 发现层失败不挡主流程 */ })
    void listUsers({ limit: 2000 })
      .then((page) => {
        const options = (page.items ?? [])
          .filter((user) => user.status !== 'left')
          .map((user) => ({
            value: user.user_id,
            label: `${user.nick || user.username || '未命名'} · #${user.user_id}${user.title ? ` · ${user.title}` : ''}`,
          }))
        setSimUsers(options)
      })
      .catch(() => { /* 无用户列表权限时仍可手填 ID */ })
  }, [])

  const openChunk = (chunkId: number) => setPeekChunkId(chunkId)

  const resetConversation = () => {
    const id = newConversationId()
    try {
      sessionStorage.setItem(CONV_KEY, id)
    } catch {
      /* ignore */
    }
    setConversationId(id)
    setResult(null)
    saveLastResult(null)
    message.success('已开启新会话（上一轮上下文不再带入）')
  }

  const runQuery = async (query: string) => {
    const q = query.trim()
    if (!q) {
      message.error('请输入问题')
      return
    }
    form.setFieldsValue({ query: q })
    const v = form.getFieldsValue()
    const simulate = canSimulate && v.identity === 'simulate'
    if (simulate && (!v.sim_user || !String(v.sim_reason ?? '').trim())) {
      message.error('模拟问答需要选择被测用户并填写原因（会写安全审计）')
      return
    }
    setLoading(true)
    try {
      if (simulate) {
        // 以被测用户身份走**完整问答**（检索 + 生成）：验证的是"他问这句会得到什么答复"，
        // 只回检索块看不出拒答/引用/忠实度。
        const body = await debugSimulate({
          query: q,
          user_id: Number(v.sim_user),
          reason: String(v.sim_reason).trim(),
          mode: v.mode === 'numeric' ? 'numeric' : 'prose',
        })
        setResult(body)
        saveLastResult(body)
        message.success(`已按用户 #${body.simulated_user} 身份问答`)
      } else {
        const body: DebugQueryBody = {
          query: q,
          mode: v.mode === 'numeric' ? 'numeric' : 'prose',
          conversation_id: conversationId,
          rerank_enabled: Boolean(v.rerank_enabled),
        }
        if (v.dense_top_k != null) body.dense_top_k = Number(v.dense_top_k)
        if (v.sparse_top_k != null) body.sparse_top_k = Number(v.sparse_top_k)
        if (v.rrf_k != null) body.rrf_k = Number(v.rrf_k)
        if (v.rerank_keep != null) body.rerank_keep = Number(v.rerank_keep)
        if (v.rerank_min_score != null) body.rerank_min_score = Number(v.rerank_min_score)
        const next = await debugQuery(body)
        setResult(next)
        // 刷新后还能看到刚才这轮（sessionStorage 与 conversation_id 同生命周期）
        saveLastResult(next)
      }
    } catch (err) { message.error(err instanceof Error ? err.message : String(err)) }
    finally { setLoading(false) }
  }

  const run = async () => {
    const v = await form.validateFields()
    await runQuery(String(v.query || ''))
  }

  const runChip = (question: string) => {
    void runQuery(question)
  }

  const loadShards = async () => {
    try { setShards(await debugShards()) }
    catch (err) { message.error(err instanceof Error ? err.message : String(err)) }
  }

  const runDocChunkSearch = async () => {
    const v = await docSearchForm.validateFields()
    const docId = Number(v.doc_id)
    if (!Number.isFinite(docId) || docId <= 0) {
      message.error('请选择或填写文档 ID')
      return
    }
    setDocSearchLoading(true)
    try {
      const resp = await searchDocumentChunks(docId, { q: v.q || '', limit: 50 })
      setDocHits(resp.chunks ?? [])
      if (!(resp.chunks ?? []).length) message.info('该文档没有匹配的分块')
    } catch (err) { message.error(err instanceof Error ? err.message : String(err)) }
    finally { setDocSearchLoading(false) }
  }

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <PageHeader
        eyebrow="RAG WORKBENCH"
        title="检索调试台"
        description="验证问答效果，追踪权限、召回与精排链路；参数仅作用于当前请求。"
        extra={<Tag color="blue">不影响全局配置</Tag>}
      />
      <Card className="ekbs-playground-query">
        <Form form={form} layout="vertical" initialValues={{ rerank_enabled: true }}>
          <Form.Item name="query" label="问题" rules={[{ required: true, message: '请输入问题' }]}>
            <Input.TextArea rows={2} placeholder="如：年假有多少天；下一轮可追问「能介绍详细点吗？」" />
          </Form.Item>
          <div className="ekbs-query-settings">
            {canSimulate ? (
              <Form.Item name="identity" label="身份" initialValue="self">
                <Radio.Group>
                  <Radio.Button value="self">当前身份</Radio.Button>
                  <Radio.Button value="simulate">模拟用户</Radio.Button>
                </Radio.Group>
              </Form.Item>
            ) : null}
            <Form.Item name="mode" label="作答模式" initialValue="prose">
              <Radio.Group>
                <Radio.Button value="prose">业务问答</Radio.Button>
                <Radio.Button value="numeric">取数</Radio.Button>
              </Radio.Group>
            </Form.Item>
            <div className="ekbs-query-run-group">
              <Form.Item name="rerank_enabled" label="启用精排" valuePropName="checked">
                <Switch />
              </Form.Item>
              <Button type="primary" icon={<SendOutlined />} loading={loading} onClick={() => void run()}>
                {identity === 'simulate' ? '以该身份问答' : '检索并生成'}
              </Button>
            </div>
            {canSimulate && identity === 'simulate' ? (
              <>
                <Form.Item
                  name="sim_user"
                  label="被测用户"
                  rules={[{ required: true, message: '请选择用户' }]}
                  className="ekbs-query-sim-field"
                >
                  <Select
                    showSearch
                    placeholder="选择用户"
                    optionFilterProp="label"
                    options={simUsers}
                  />
                </Form.Item>
                <Form.Item
                  name="sim_reason"
                  label="模拟原因"
                  rules={[{ required: true, message: '请填写原因（会写安全审计）' }]}
                  className="ekbs-query-sim-field"
                >
                  <Input placeholder="如：核对工程部能否搜到本部门文件" maxLength={200} />
                </Form.Item>
              </>
            ) : null}
          </div>
          {/* D22-P0：空态示例问 chips —— 尚无结果时展示，点击即填入并跑 /rag/debug/query */}
          {!result && (catalog?.suggestions?.length ?? 0) > 0 ? (
            <div className="ekbs-discovery-chips" style={{ marginBottom: 12 }}>
              <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 6 }}>
                试试这些问题（按你当前可见文档过滤）：
              </Typography.Text>
              <Space size={[8, 8]} wrap>
                {catalog!.suggestions.map((s) => (
                  <Button
                    key={s.question}
                    size="small"
                    disabled={loading}
                    onClick={() => runChip(s.question)}
                  >
                    {s.question}
                  </Button>
                ))}
              </Space>
            </div>
          ) : null}
          <Collapse
            className="ekbs-query-advanced"
            items={[
              {
                key: 'advanced',
                label: '高级检索参数 · 向量 / BM25 / RRF / 精排',
                children: (
                  <div className="ekbs-query-params">
                    <Form.Item name="dense_top_k" label="向量 top_k">
                      <InputNumber min={1} max={200} placeholder="30" />
                    </Form.Item>
                    <Form.Item name="sparse_top_k" label="BM25 top_k">
                      <InputNumber min={1} max={200} placeholder="30" />
                    </Form.Item>
                    <Form.Item name="rrf_k" label="RRF k">
                      <InputNumber min={1} max={1000} placeholder="60" />
                    </Form.Item>
                    <Form.Item name="rerank_keep" label="精排 keep">
                      <InputNumber min={1} max={50} placeholder="5" />
                    </Form.Item>
                    <Form.Item name="rerank_min_score" label="精排阈值">
                      <InputNumber min={0} max={1} step={0.05} placeholder="dev 0.30 / 云 0.65" />
                    </Form.Item>
                  </div>
                ),
              },
            ]}
          />
          <div className="ekbs-query-actions">
            <div className="ekbs-query-actions-main">
              <Button icon={<NodeIndexOutlined />} onClick={() => void loadShards()}>查看权限路由</Button>
              <Button icon={<PlusOutlined />} onClick={resetConversation}>新会话</Button>
            </div>
            <span className="ekbs-conversation-id" title={conversationId}>
              会话 <span className="ekbs-mono">{conversationId}</span>
            </span>
          </div>
          <p className="ekbs-query-note">
            融合方式固定为 RRF。同一会话中的连续提问会带入上下文，并自动处理指代与追问。
          </p>
        </Form>
      </Card>

      {result ? (
        <>
          {/* 模拟问答：本次作答用的是被测用户身份，把身份/可见分片/命中块一起摆出来 */}
          {simInfo ? (
            <Card size="small" title="模拟身份问答（高危操作，已写安全审计）">
              <Descriptions size="small" column={2} bordered>
                <Descriptions.Item label="操作者">#{simInfo.operator}</Descriptions.Item>
                <Descriptions.Item label="被测用户">#{simInfo.simulated_user}</Descriptions.Item>
                <Descriptions.Item label="密级">
                  <ClearanceTag level={simInfo.simulated_perm.clearance} />
                </Descriptions.Item>
                <Descriptions.Item label="原因">{simInfo.reason}</Descriptions.Item>
                <Descriptions.Item label="可见分片" span={2}>
                  {simInfo.simulated_perm.visible_shards.length
                    ? simInfo.simulated_perm.visible_shards.map((shard) => (
                        <Tag key={shard} color="blue">{shard}</Tag>
                      ))
                    : '无'}
                </Descriptions.Item>
              </Descriptions>
              <Table
                style={{ marginTop: 12 }}
                size="small"
                rowKey="chunk_id"
                pagination={{ pageSize: 8 }}
                dataSource={simInfo.chunks}
                locale={{ emptyText: '没有命中分块' }}
                columns={[
                  {
                    title: 'chunk',
                    dataIndex: 'chunk_id',
                    width: 90,
                    render: (id: number) => (
                      <Typography.Link onClick={() => openChunk(id)} className="ekbs-mono">{id}</Typography.Link>
                    ),
                  },
                  { title: '文档', dataIndex: 'doc_title', ellipsis: true },
                  { title: '分片', dataIndex: 'shard_id', width: 160 },
                  { title: '标题路径', dataIndex: 'heading_path', ellipsis: true },
                  {
                    title: '精排',
                    dataIndex: 'rerank_score',
                    width: 90,
                    render: (score: number | null) => (score == null ? '-' : score.toFixed(3)),
                  },
                ]}
              />
            </Card>
          ) : null}
          <Card className="ekbs-playground-results" title="问答与检索链路" styles={{ body: { paddingTop: 12 } }}>
            <PipelineMonitor
              result={result}
              monitor={result.pipeline_monitor}
              onOpenChunk={openChunk}
              onRetryQuestion={runChip}
            />
          </Card>
        </>
      ) : null}

      <div className="ekbs-playground-support-grid">
        {catalog ? (
          <Card
            title={(() => {
              const n = catalog.document_count ?? catalog.documents?.length ?? 0
              return n >= 100 ? `可见文档（已加载 ${n}，可能未列全）` : `可见文档（${n}）`
            })()}
            size="small"
          >
            {(catalog.documents?.length ?? 0) === 0 ? (
              <Typography.Text type="secondary">当前账号没有可见的已发布文档。</Typography.Text>
            ) : (
              <ul className="ekbs-discovery-docs ekbs-visible-docs">
                {catalog.documents.map((d) => (
                  <li key={d.doc_id}>
                    <Typography.Text>{d.title || '未命名'}</Typography.Text>
                    <Typography.Text type="secondary" className="ekbs-mono" style={{ marginLeft: 8 }}>
                      #{d.doc_id}
                      {personalOwnerText(d) ? ` · ${personalOwnerText(d)}` : d.kb_code ? ` · ${d.kb_code}` : ''}
                    </Typography.Text>
                  </li>
                ))}
              </ul>
            )}
          </Card>
        ) : null}

        <Card title="文档块检索" size="small">
          <Typography.Paragraph type="secondary" style={{ marginTop: 0 }}>
            在指定文档内按关键词扫分块（不走全库 RAG）。点 chunk_id 可查看全文，也可跳转分块预览。
          </Typography.Paragraph>
          <Form form={docSearchForm} layout="inline" className="ekbs-doc-search-form" style={{ marginBottom: 12 }}>
            <Form.Item name="doc_id" rules={[{ required: true, message: '请选择文档' }]} style={{ minWidth: 280 }}>
              <Select
                showSearch
                allowClear
                placeholder="选择文档"
                optionFilterProp="label"
                options={docOptions.map((d) => ({
                  value: d.doc_id,
                  label: `${d.title || '未命名'} (#${d.doc_id})`,
                }))}
              />
            </Form.Item>
            <Form.Item name="q" style={{ minWidth: 220 }}>
              <Input placeholder="关键词（可空=浏览前 50 块）" allowClear />
            </Form.Item>
            <Button type="primary" loading={docSearchLoading} onClick={() => void runDocChunkSearch()}>
              检索文档块
            </Button>
          </Form>
          {docHits.length > 0 ? (
            <Table<ChunkNode>
              size="small"
              rowKey="chunk_id"
              pagination={{ pageSize: 10 }}
              dataSource={docHits}
              columns={[
                {
                  title: 'chunk',
                  dataIndex: 'chunk_id',
                  width: 90,
                  render: (id: number) => (
                    <Typography.Link onClick={() => openChunk(id)} className="ekbs-mono">{id}</Typography.Link>
                  ),
                },
                { title: '类型', dataIndex: 'chunk_type', width: 80 },
                { title: '标题路径', dataIndex: 'heading_path', ellipsis: true },
                {
                  title: '摘要',
                  dataIndex: 'content_head',
                  ellipsis: true,
                  render: (_: unknown, row: ChunkNode) => row.content_head || row.content?.slice(0, 120) || '-',
                },
                {
                  title: '多模态',
                  width: 110,
                  render: (_: unknown, row: ChunkNode) =>
                    row.chunk_type === 'figure' ? (
                      row.figure_mm_indexed ? <Tag color="purple">已索引</Tag> : <Tag color="orange">未索引</Tag>
                    ) : (
                      '-'
                    ),
                },
              ]}
            />
          ) : null}
        </Card>
      </div>

      <ChunkPeekDrawer
        chunkId={peekChunkId}
        open={peekChunkId != null}
        onClose={() => setPeekChunkId(null)}
      />

      {shards ? (
        <Card title="权限路由（当前身份）">
          <Descriptions size="small" column={2} bordered>
            <Descriptions.Item label="用户">{shards.user_id}</Descriptions.Item>
            <Descriptions.Item label="密级"><ClearanceTag level={shards.clearance} /></Descriptions.Item>
            <Descriptions.Item label="部门链" span={2}>{shards.dept_chain.join(' / ') || '-'}</Descriptions.Item>
            <Descriptions.Item label="可见分片" span={2}>
              {shards.visible_shards.map((s) => <Tag key={s} color="blue">{s}</Tag>)}
            </Descriptions.Item>
            <Descriptions.Item label="ACL allow" span={2}>
              {shards.acl_allow_shards?.length ? shards.acl_allow_shards.map((s) => <Tag key={s} color="green">{s}</Tag>) : '-'}
            </Descriptions.Item>
            <Descriptions.Item label="ACL deny" span={2}>
              {shards.acl_deny_shards?.length ? shards.acl_deny_shards.map((s) => <Tag key={s} color="red">{s}</Tag>) : '-'}
            </Descriptions.Item>
            <Descriptions.Item label="命中部门码" span={2}>{shards.matched_dept_codes?.join('、') || '-'}</Descriptions.Item>
          </Descriptions>
          {shards.warnings?.length ? (
            <Alert style={{ marginTop: 12 }} type="warning" showIcon message="警告" description={shards.warnings.join('；')} />
          ) : null}
        </Card>
      ) : null}

      {/* 权限模拟已并入上方「检索并生成」的身份选择（当前身份 / 模拟用户），
          不再单独占一张卡片：模拟也走完整问答（检索 + 生成），与正常问答同一套结果渲染。 */}
    </Space>
  )
}
