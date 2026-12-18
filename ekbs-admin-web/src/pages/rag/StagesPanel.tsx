/**
 * 检索调试台「逐跳明细」面板（方案 05 §4.7 的第 1–5 跳）。
 *
 * 只渲染**后端真的返回了的**段落（`stages` 的每个子段都是可选的：拒答会提前 return，
 * 此时只剩 `params`）。不确定的字段一律不猜、不补零 —— 见 `./playgroundData.ts` 的解析注释。
 */
import { useState } from 'react'
import { Alert, Badge, Card, Col, Collapse, Row, Space, Table, Tag, Tooltip, Typography } from 'antd'
import { QuestionCircleOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import EmptyState from '@/components/EmptyState'
import type { DensePerShard, DebugStages, ExpandRow, StageParams } from './playgroundData'
import { LIST_PREVIEW_LIMIT, STAGE_TITLES, stageSectionKeys } from './playgroundData'

/** 命中数 + 前 N 条，N 由 `expanded` 决定（超过 5 条折叠，避免刷屏）。 */
function preview<T>(rows: T[], expanded: boolean, limit = LIST_PREVIEW_LIMIT): T[] {
  return expanded ? rows : rows.slice(0, limit)
}

function ExpandHint({ total, expanded, onToggle }: { total: number; expanded: boolean; onToggle: () => void }) {
  if (total <= LIST_PREVIEW_LIMIT) return null
  return (
    <Typography.Link onClick={onToggle} style={{ fontSize: 12 }}>
      {expanded ? '收起' : `展开其余 ${total - LIST_PREVIEW_LIMIT} 条（共 ${total}）`}
    </Typography.Link>
  )
}

function ParamsCard({ params }: { params: StageParams }) {
  const rows = Object.entries(params).map(([key, value]) => ({ key, value }))
  return (
    <Collapse
      size="small"
      items={[
        {
          key: 'params',
          label: `生效参数（${rows.length} 项，与表单覆盖一致）`,
          children: (
            <>
              <Row gutter={[8, 4]}>
                {rows.map((row) => (
                  <Col xs={12} sm={8} md={6} key={row.key}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {row.key}
                    </Typography.Text>
                    <div className="ekbs-mono">{row.value === null ? '-' : String(row.value)}</div>
                  </Col>
                ))}
              </Row>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                来自 `RetrievalOverrides.effective()`，不是磁盘上的全局 YAML。
              </Typography.Text>
            </>
          ),
        },
      ]}
    />
  )
}

function DenseCard({ dense }: { dense: NonNullable<DebugStages['dense']> }) {
  const [expanded, setExpanded] = useState(false)
  const total = dense.perShard.reduce((sum, shard) => sum + shard.hits.length, 0)
  // 只渲染有命中的分片：没有任何向量的分片在调试台里是一块空卡片，只会造成误导。
  const visibleShards = dense.perShard.filter((shard) => shard.hits.length > 0)
  return (
    <Card
      size="small"
      title={
        <Space size={8}>
          <span>第 1 跳 · 向量召回（逐分片）</span>
          <Badge count={total} showZero color="#1677ff" />
        </Space>
      }
      extra={
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          requested_top_k={dense.requestedTopK ?? '-'} · 合并候选 {dense.mergedChunkIds.length} 条
        </Typography.Text>
      }
    >
      {visibleShards.length === 0 ? (
        <EmptyState description="本次没有分片级向量命中明细" />
      ) : (
        <>
          {visibleShards.map((shard) => (
            <ShardHits key={shard.shard_id} shard={shard} expanded={expanded} />
          ))}
          <ExpandHint total={total} expanded={expanded} onToggle={() => setExpanded((v) => !v)} />
        </>
      )}
    </Card>
  )
}

function ShardHits({ shard, expanded }: { shard: DensePerShard; expanded: boolean }) {
  const columns: ColumnsType<{ faiss_row: number | null; score: number | null }> = [
    {
      title: '#',
      width: 48,
      render: (_v, _row, index) => index + 1,
    },
    {
      title: 'faiss_row',
      dataIndex: 'faiss_row',
      width: 120,
      render: (value: number | null) => (value == null ? '-' : String(value)),
    },
    {
      title: '相似度',
      dataIndex: 'score',
      width: 140,
      render: (value: number | null) => (value == null ? '-' : value.toFixed(6)),
    },
  ]
  return (
    <div style={{ marginBottom: 12 }}>
      <Space size={8} style={{ marginBottom: 4 }}>
        <Tag color="blue">{shard.shard_id}</Tag>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          命中 {shard.hits.length} 条
        </Typography.Text>
      </Space>
      <Table
        size="small"
        rowKey={(_row, index) => `${shard.shard_id}-${index ?? 0}`}
        columns={columns}
        dataSource={preview(shard.hits, expanded)}
        pagination={false}
        locale={{ emptyText: <EmptyState description="该分片本次没有向量命中" /> }}
      />
    </div>
  )
}

function ChunkLink({
  value,
  onOpen,
}: {
  value: number | null
  onOpen?: (chunkId: number) => void
}) {
  if (value == null) return <>-</>
  if (!onOpen) return <>{String(value)}</>
  return (
    <Typography.Link onClick={() => onOpen(value)} className="ekbs-mono">
      {value}
    </Typography.Link>
  )
}

function SparseCard({
  sparse,
  onOpenChunk,
}: {
  sparse: NonNullable<DebugStages['sparse']>
  onOpenChunk?: (chunkId: number) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const columns: ColumnsType<NonNullable<DebugStages['sparse']>['hits'][number]> = [
    { title: '#', width: 48, render: (_v, _row, index) => index + 1 },
    {
      title: 'chunk_id',
      dataIndex: 'chunk_id',
      width: 120,
      render: (value: number | null) => <ChunkLink value={value} onOpen={onOpenChunk} />,
    },
    {
      title: 'BM25 分数',
      dataIndex: 'bm25',
      width: 140,
      render: (value: number | null) => (value == null ? '-' : value.toFixed(4)),
    },
    { title: '分片', dataIndex: 'shard_id', render: (value: string | null) => value ?? '-' },
  ]
  return (
    <Card
      size="small"
      title={
        <Space size={8}>
          <span>第 2 跳 · BM25 召回（SQLite FTS5）</span>
          <Badge count={sparse.hits.length} showZero color="geekblue" />
        </Space>
      }
      extra={
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          requested_top_k={sparse.requestedTopK ?? '-'}
        </Typography.Text>
      }
    >
      <Table
        size="small"
        rowKey={(_row, index) => `sparse-${index ?? 0}`}
        columns={columns}
        dataSource={preview(sparse.hits, expanded)}
        pagination={false}
        locale={{ emptyText: <EmptyState description="本次没有 BM25 命中" /> }}
      />
      <ExpandHint total={sparse.hits.length} expanded={expanded} onToggle={() => setExpanded((v) => !v)} />
    </Card>
  )
}

function RrfCard({
  rrf,
  onOpenChunk,
}: {
  rrf: NonNullable<DebugStages['rrf']>
  onOpenChunk?: (chunkId: number) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const columns: ColumnsType<NonNullable<DebugStages['rrf']>['fused'][number]> = [
    { title: '排名', width: 64, render: (_v, _row, index) => index + 1 },
    {
      title: 'chunk_id',
      dataIndex: 'chunk_id',
      width: 120,
      render: (value: number | null) => <ChunkLink value={value} onOpen={onOpenChunk} />,
    },
    {
      title: 'RRF 分',
      dataIndex: 'score',
      render: (value: number | null) => (value == null ? '-' : value.toFixed(8)),
    },
  ]
  return (
    <Card
      size="small"
      title={
        <Space size={8}>
          <span>第 3 跳 · RRF（稠密+稀疏）</span>
          <Tag color="purple">RRF</Tag>
          <Tag>k={rrf.k ?? '-'}</Tag>
          <Badge count={rrf.fused.length} showZero color="purple" />
        </Space>
      }
    >
      <Table
        size="small"
        rowKey={(_row, index) => `rrf-${index ?? 0}`}
        columns={columns}
        dataSource={preview(rrf.fused, expanded)}
        pagination={false}
        locale={{ emptyText: <EmptyState description="没有融合结果（本次召回应为空）" /> }}
      />
      <ExpandHint total={rrf.fused.length} expanded={expanded} onToggle={() => setExpanded((v) => !v)} />
    </Card>
  )
}

function RerankCard({
  rerank,
  onOpenChunk,
}: {
  rerank: NonNullable<DebugStages['rerank']>
  onOpenChunk?: (chunkId: number) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const { minScore, keep } = rerank
  type RerankRow = NonNullable<DebugStages['rerank']>['scores'][number] & {
    decision: string
    rank: number
  }
  // 判定必须按全量精排名次算，再 preview；否则折叠预览里的 index 错位会把 keep 内叶子标成超输出。
  const decided: RerankRow[] = rerank.scores.map((row, index) => {
    let decision = '—'
    if (row.rerank_score != null && minScore != null && row.rerank_score < minScore) {
      decision = '✖ 低于阈值'
    } else if (rerank.admitMode !== 'min_score' && keep != null && index >= keep) {
      decision = '— 超 keep'
    } else if (row.rerank_score != null) {
      // 「进扩展」≠「必然进模型上下文」：同表折叠 / prompt 预算裁剪会再丢
      decision = '✔ 进扩展'
    }
    return { ...row, decision, rank: index + 1 }
  })
  const rows = preview(decided, expanded)
  const columns: ColumnsType<RerankRow> = [
    { title: '排名', width: 64, dataIndex: 'rank' },
    {
      title: 'chunk_id',
      dataIndex: 'chunk_id',
      width: 120,
      render: (value: number | null) => <ChunkLink value={value} onOpen={onOpenChunk} />,
    },
    {
      title: 'rerank 分数',
      dataIndex: 'rerank_score',
      width: 140,
      render: (value: number | null) => (value == null ? '-' : value.toFixed(4)),
    },
    {
      title: '判定',
      dataIndex: 'decision',
      render: (value: string) => <span>{value}</span>,
    },
  ]

  return (
    <Card
      size="small"
      title={
        <Space size={8}>
          <span>第 4 跳 · Rerank 精排</span>
          <Badge
            status={rerank.enabled === false ? 'default' : 'success'}
            text={rerank.enabled === false ? '本次未启用' : '已启用'}
          />
          <Badge count={rerank.scores.length} showZero color="cyan" />
        </Space>
      }
      extra={
        <Space size={6}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            requested_top_n={rerank.requestedTopN ?? '-'} ·{' '}
            {rerank.admitMode === 'min_score' ? '达标即进' : `keep=${rerank.keep ?? '-'}`} · min_score=
            {rerank.minScore ?? '-'}
          </Typography.Text>
          <Tooltip title="✔ 进扩展 = 进入父块/整表扩展候选，不等于最终都进模型上下文；同表多叶子会折叠，超预算还会裁掉尾部">
            <QuestionCircleOutlined style={{ color: '#8c8c8c' }} />
          </Tooltip>
        </Space>
      }
    >
      <Table
        size="small"
        rowKey={(_row, index) => `rerank-${index ?? 0}`}
        columns={columns}
        dataSource={rows}
        pagination={false}
        locale={{ emptyText: <EmptyState description="没有精排分数（可能未启用或候选为空）" /> }}
      />
      <ExpandHint total={rerank.scores.length} expanded={expanded} onToggle={() => setExpanded((v) => !v)} />
    </Card>
  )
}

function C5Card({
  c5,
  onOpenChunk,
}: {
  c5: NonNullable<DebugStages['c5']>
  onOpenChunk?: (chunkId: number) => void
}) {
  const renderIds = (ids: number[]) => {
    if (!ids.length) return '—'
    if (!onOpenChunk) return ids.join(', ')
    return (
      <Space size={[4, 4]} wrap>
        {ids.map((id) => (
          <Typography.Link key={id} onClick={() => onOpenChunk(id)} className="ekbs-mono">
            {id}
          </Typography.Link>
        ))}
      </Space>
    )
  }
  return (
    <Card
      size="small"
      title={
        <Space size={8}>
          <span>第 4.5 跳 · C5 密级闸门</span>
          <Tag color="green">保留 {c5.kept.length}</Tag>
          <Tag color={c5.dropped.length ? 'red' : 'default'}>拦截 {c5.dropped.length}</Tag>
        </Space>
      }
      extra={
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          被拦截的分块不得进入任何下游
        </Typography.Text>
      }
    >
      <Row gutter={[16, 8]}>
        <Col xs={24} md={12}>
          <Typography.Text type="secondary">kept（进入上下文）</Typography.Text>
          <div className="ekbs-mono">{renderIds(c5.kept)}</div>
        </Col>
        <Col xs={24} md={12}>
          <Typography.Text type="secondary">dropped（被 C5 拦截）</Typography.Text>
          <div className="ekbs-mono" style={{ color: c5.dropped.length ? '#ff4d4f' : undefined }}>
            {renderIds(c5.dropped)}
          </div>
        </Col>
      </Row>
    </Card>
  )
}

function ExpandCard({
  expand,
  onOpenChunk,
}: {
  expand: NonNullable<DebugStages['expand']>
  onOpenChunk?: (chunkId: number) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const columns: ColumnsType<ExpandRow> = [
    {
      title: '上下文块',
      dataIndex: 'context_chunk_id',
      width: 130,
      render: (value: number | null) => <ChunkLink value={value} onOpen={onOpenChunk} />,
    },
    {
      title: '精排来源',
      dataIndex: 'source_chunk_id',
      width: 130,
      render: (value: number | null) => <ChunkLink value={value} onOpen={onOpenChunk} />,
    },
    {
      title: '精排名次',
      dataIndex: 'rerank_rank',
      width: 90,
      render: (value: number | null) => (value == null ? '-' : `#${value}`),
    },
    {
      title: '分数',
      dataIndex: 'rerank_score',
      width: 100,
      render: (value: number | null) => (value == null ? '-' : value.toFixed(4)),
    },
    {
      title: '标题路径',
      dataIndex: 'heading_path',
      ellipsis: true,
      render: (value: string | null) => value ?? '-',
    },
  ]
  const renderIds = (ids: number[]) => {
    if (!ids.length) return '—'
    if (!onOpenChunk) return ids.join(', ')
    return (
      <Space size={[4, 4]} wrap>
        {ids.map((id) => (
          <Typography.Link key={id} onClick={() => onOpenChunk(id)} className="ekbs-mono">
            {id}
          </Typography.Link>
        ))}
      </Space>
    )
  }
  return (
    <Card
      size="small"
      title={
        <Space size={8}>
          <span>第 5 跳 · 上下文扩展（父块/整表）</span>
          <Badge
            status={expand.enabled === false ? 'default' : 'success'}
            text={expand.enabled === false ? '本次未启用' : '已启用'}
          />
          <Badge count={expand.expanded.length} showZero color="orange" />
        </Space>
      }
      extra={
        <Space size={6}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            去重 {expand.deduped ?? '-'} 条
          </Typography.Text>
          {/* 这是用户最容易误解的一跳：父块不在 rerank 候选里不是异常，是设计 */}
          <Tooltip title="精排只给检索单元打分；父块/整表容器是精排后扩展的上下文，不在精排候选里属正常">
            <QuestionCircleOutlined style={{ color: '#8c8c8c' }} />
          </Tooltip>
        </Space>
      }
    >
      {expand.collapsedKeptIds.length > 0 ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="精排保留叶子被同表/同父块折叠"
          description={
            <span>
              keep 叶子 {renderIds(expand.keptLeafIds)} 中，
              {renderIds(expand.collapsedKeptIds)} 与更高分叶子展开到同一父块/整表，去重后溯源只保留首次来源。
              模型上下文里仍有这些表的内容，只是「来源」列不会再指向被折叠的叶子 —— 这与 Rerank 条数不一致是预期行为。
            </span>
          }
        />
      ) : null}
      <Table
        size="small"
        rowKey={(_row, index) => `expand-${index ?? 0}`}
        columns={columns}
        dataSource={preview(expand.expanded, expanded)}
        pagination={false}
        locale={{
          emptyText: <EmptyState description="本次没有发生上下文扩展（未启用 parent_expand，或精排块本身就是上下文块）" />,
        }}
      />
      <ExpandHint
        total={expand.expanded.length}
        expanded={expanded}
        onToggle={() => setExpanded((v) => !v)}
      />
    </Card>
  )
}

export function stagePanelKeys(stages: DebugStages, opts?: { showRerank?: boolean }): string[] {
  const showRerank = opts?.showRerank ?? false
  return stageSectionKeys(stages).filter((key) => (showRerank ? true : key !== 'rerank'))
}

export default function StagesPanel({
  stages,
  onOpenChunk,
  showRerank = false,
}: {
  stages: DebugStages
  /** 精排明细在流水「精排块预览」展示，默认不在此重复 */
  showRerank?: boolean
  onOpenChunk?: (chunkId: number) => void
}) {
  const keys = stagePanelKeys(stages, { showRerank })
  if (keys.length === 0) {
    return (
      <Alert
        type="info"
        showIcon
        message="本次响应没有逐跳明细"
        description="后端只有在 `collect_debug=True` 时才回 `stages`；拒答路径会提前返回，因此可能只剩 `params`。"
      />
    )
  }
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      {stages.params ? <ParamsCard params={stages.params} /> : null}
      {stages.dense ? <DenseCard dense={stages.dense} /> : null}
      {stages.sparse ? <SparseCard sparse={stages.sparse} onOpenChunk={onOpenChunk} /> : null}
      {stages.rrf ? <RrfCard rrf={stages.rrf} onOpenChunk={onOpenChunk} /> : null}
      {showRerank && stages.rerank ? (
        <RerankCard rerank={stages.rerank} onOpenChunk={onOpenChunk} />
      ) : null}
      {stages.c5 ? <C5Card c5={stages.c5} onOpenChunk={onOpenChunk} /> : null}
      {stages.expand ? <ExpandCard expand={stages.expand} onOpenChunk={onOpenChunk} /> : null}
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {keys.map((key) => STAGE_TITLES[key] ?? key).join(' → ')}
        {showRerank ? '' : '（精排见下方「精排块预览」）'}
        {onOpenChunk ? ' · 点击 chunk_id 可查看块内容' : ''}
      </Typography.Text>
    </Space>
  )
}
