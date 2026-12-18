/**
 * 一轮问答的检索记录，版式与检索控制台流水对齐：
 * 耗时明细 → 查询改写 → 检索记录（精排/引用块）→ 回答。
 *
 * 审计不存向量/BM25/RRF 全量候选，也不回片段全文。这里用已落库的耗时、改写句、
 * 引用（含文档标题与精排分）和上下文块 id，按控制台同一套卡片展示。
 * 点 chunk 打开与控制台相同的分块抽屉。
 */
import { useState, type ReactNode } from 'react'
import { Alert, Card, Collapse, Flex, Space, Tag, Tooltip, Typography } from 'antd'
import { FileSearchOutlined, WarningOutlined } from '@ant-design/icons'
import { Link } from 'react-router-dom'
import AnswerMarkdown from '@/components/AnswerMarkdown'
import ChunkPeekDrawer from '@/components/ChunkPeekDrawer'
import FigureThumb from '@/components/FigureThumb'
import TimingChain from '@/pages/rag/TimingChain'
import { formatMs, formatTime } from '@/utils/format'
import {
  citationSourceOf,
  textOrDash,
  turnPipelineTimings,
  turnRefusedOf,
  type QaCitation,
  type QaTurn,
} from './qaLogHelpers'

function StepLabel({
  index,
  title,
  hint,
  tags,
}: {
  index: number
  title: string
  hint?: string
  tags?: ReactNode
}) {
  return (
    <Space size={8} wrap style={{ width: '100%' }}>
      <Typography.Text type="secondary" style={{ fontVariantNumeric: 'tabular-nums', minWidth: 28 }}>
        {String(index).padStart(2, '0')}
      </Typography.Text>
      <Typography.Text strong>{title}</Typography.Text>
      {hint ? (
        <Typography.Text type="secondary" ellipsis style={{ maxWidth: 420 }}>
          {hint}
        </Typography.Text>
      ) : null}
      {tags}
    </Space>
  )
}

function CitationBody({
  citation,
  onOpenChunk,
}: {
  citation: QaCitation
  onOpenChunk: (chunkId: number) => void
}) {
  const aclBad = citation.aclResult && citation.aclResult !== 'pass'
  const pageBad = citation.pageCheck && citation.pageCheck !== 'pass'
  const page =
    citation.pageFrom != null && citation.pageTo != null
      ? `p.${citation.pageFrom}-${citation.pageTo}`
      : citation.pageFrom != null
        ? `p.${citation.pageFrom}`
        : ''

  return (
    <Space direction="vertical" size={6} style={{ width: '100%' }}>
      <Space size={8} wrap>
        {citation.docTitle ? <Typography.Text>{citation.docTitle}</Typography.Text> : null}
        {citation.docVersion ? (
          <Typography.Text type="secondary">版本 {citation.docVersion}</Typography.Text>
        ) : null}
        {page ? <Typography.Text type="secondary">{page}</Typography.Text> : null}
        {citation.headingPath ? (
          <Typography.Text type="secondary">路径：{citation.headingPath}</Typography.Text>
        ) : null}
        {aclBad ? (
          <Tooltip title="该引用在生成时未通过 ACL 校验，可能已被回收或越权">
            <Tag color="red" icon={<WarningOutlined />}>
              ACL {citation.aclResult}
            </Tag>
          </Tooltip>
        ) : null}
        {pageBad ? (
          <Tooltip title="引用页码超出文档页数范围">
            <Tag color="orange" icon={<WarningOutlined />}>
              页码 {citation.pageCheck}
            </Tag>
          </Tooltip>
        ) : null}
        {citation.chunkId != null ? (
          <Typography.Link onClick={() => onOpenChunk(citation.chunkId!)}>打开分块</Typography.Link>
        ) : null}
        {citation.docId != null ? (
          <Link to={`/docs/${citation.docId}`}>
            <FileSearchOutlined /> 查看文档
          </Link>
        ) : null}
      </Space>
      {citation.figureId ? (
        <div>
          <Typography.Text type="secondary">图 {citation.figureId}</Typography.Text>
          <div style={{ marginTop: 4 }}>
            <FigureThumb chunkId={citation.chunkId} title={`图 ${citation.figureId}`} />
          </div>
        </div>
      ) : null}
    </Space>
  )
}

export interface QaTurnItemProps {
  turn: QaTurn
}

function promptTitle(role: string): string {
  if (role === 'system') return '系统提示词'
  if (role === 'user') return '用户提示词'
  return role || '提示词'
}

function RewritePrompts({ prompts }: { prompts: QaTurn['rewritePrompts'] }) {
  if (prompts == null) {
    return (
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        这条记录生成时还没有保存改写提示词。
      </Typography.Text>
    )
  }
  if (prompts.length === 0) {
    return (
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        这次没有调用改写模型，没有提示词。
      </Typography.Text>
    )
  }
  return (
    <>
      {prompts.map((item, index) => (
        <div key={`${item.role}-${index}`}>
          <Typography.Text type="secondary">{promptTitle(item.role)}</Typography.Text>
          <Typography.Paragraph
            style={{ marginBottom: 0, whiteSpace: 'pre-wrap', maxHeight: 280, overflow: 'auto' }}
          >
            {item.content || '—'}
          </Typography.Paragraph>
        </div>
      ))}
    </>
  )
}

export default function QaTurnItem({ turn }: QaTurnItemProps) {
  const [peekId, setPeekId] = useState<number | null>(null)
  const timings = turnPipelineTimings(turn)
  const hasTiming = Object.keys(timings).length > 0
  const wall = timings.wall

  const citedChunkIds = new Set(
    turn.citations.map((citation) => citation.chunkId).filter((id): id is number => id != null),
  )
  const seenContextIds = new Set<number>()
  const contextChunkIds = turn.contextChunkIds.filter((id) => {
    if (seenContextIds.has(id)) return false
    seenContextIds.add(id)
    return true
  })
  const contextOnlyIds = contextChunkIds.filter((id) => !citedChunkIds.has(id))
  const rewritten = (turn.rewrittenQuery || '').trim()
  const question = (turn.question || '').trim()
  const rewriteChanged = Boolean(rewritten && rewritten !== question)
  const refused = turnRefusedOf(turn)

  const flowItems = [
    {
      key: 'timings',
      label: (
        <StepLabel
          index={1}
          title="耗时明细"
          hint={wall != null ? `墙钟 ${formatMs(wall)}` : undefined}
          tags={
            <>
              {timings.recall ? <Tag>召回 {formatMs(timings.recall)}</Tag> : null}
              {timings.rerank ? <Tag>精排 {formatMs(timings.rerank)}</Tag> : null}
              {timings.generate ? <Tag color="cyan">生成 {formatMs(timings.generate)}</Tag> : null}
            </>
          }
        />
      ),
      children: hasTiming ? (
        <TimingChain timings={timings} />
      ) : (
        <Alert
          type="info"
          showIcon
          message="该轮没有分阶段耗时记录"
          description="ttft / 墙钟 / 召回 / 精排 / 生成均为空，可能来自早期版本或未走检索的闲聊。"
        />
      ),
    },
    {
      key: 'rewrite',
      label: (
        <StepLabel
          index={2}
          title="查询改写"
          hint={rewriteChanged ? rewritten : undefined}
          tags={rewriteChanged ? <Tag color="purple">已改写</Tag> : <Tag>未改写</Tag>}
        />
      ),
      children: (
        <Space direction="vertical" size={8} style={{ width: '100%' }}>
          <div>
            <Typography.Text type="secondary">原始问题</Typography.Text>
            <Typography.Paragraph style={{ marginBottom: 0, whiteSpace: 'pre-wrap' }}>
              {question || '—'}
            </Typography.Paragraph>
          </div>
          <div>
            <Typography.Text type="secondary">检索用改写</Typography.Text>
            <Typography.Paragraph style={{ marginBottom: 0, whiteSpace: 'pre-wrap' }}>
              {rewritten || question || '—'}
            </Typography.Paragraph>
          </div>
          <RewritePrompts prompts={turn.rewritePrompts} />
        </Space>
      ),
    },
    {
      key: 'retrieve',
      label: (
        <StepLabel
          index={3}
          title="检索记录"
          hint="精排引用块，版式与检索控制台一致"
          tags={
            <>
              <Tag color="cyan">引用 {turn.citations.length}</Tag>
              {contextChunkIds.length ? <Tag>上下文 {contextChunkIds.length}</Tag> : null}
              {turn.rerankTopScore != null ? (
                <Typography.Text type="secondary">最高分 {turn.rerankTopScore.toFixed(4)}</Typography.Text>
              ) : null}
              {turn.candidateCount != null ? (
                <Typography.Text type="secondary">候选 {turn.candidateCount}</Typography.Text>
              ) : null}
            </>
          }
        />
      ),
      children: (
        <div>
          {turn.citations.length ? (
            turn.citations.map((citation, idx) => {
              const sourceId = citationSourceOf(citation)
              const chunkLabel =
                sourceId != null
                  ? `#${textOrDash(citation.chunkId)} ← #${sourceId}`
                  : `#${textOrDash(citation.chunkId)}`
              return (
                <Collapse
                  key={`${citation.citationId ?? citation.chunkId ?? idx}-${citation.sourceChunkId ?? ''}`}
                  size="small"
                  style={{ marginBottom: 8 }}
                  items={[
                    {
                      key: String(citation.chunkId ?? idx),
                      label: (
                        <Space size={8} wrap>
                          <Typography.Text strong>
                            #{citation.citeIndex ?? idx + 1}
                          </Typography.Text>
                          {citation.chunkId != null ? (
                            <Typography.Link
                              className="ekbs-mono"
                              onClick={(event) => {
                                event.stopPropagation()
                                setPeekId(citation.chunkId!)
                              }}
                            >
                              chunk {citation.chunkId}
                            </Typography.Link>
                          ) : (
                            <Typography.Text className="ekbs-mono">{chunkLabel}</Typography.Text>
                          )}
                          <Tag color="success">已引用</Tag>
                          {citation.rerankScore != null ? (
                            <Typography.Text type="secondary">
                              {citation.rerankScore.toFixed(4)}
                            </Typography.Text>
                          ) : null}
                          {citation.docTitle ? (
                            <Typography.Text type="secondary" ellipsis style={{ maxWidth: 280 }}>
                              {citation.docTitle}
                            </Typography.Text>
                          ) : null}
                          {sourceId != null ? (
                            <Tooltip title={`上下文块（由精排块 #${sourceId} 扩展）`}>
                              <Typography.Text type="secondary" style={{ cursor: 'help' }}>
                                分块 id：
                                <span className="ekbs-mono">{chunkLabel}</span>
                              </Typography.Text>
                            </Tooltip>
                          ) : (
                            <Typography.Text type="secondary">
                              分块 id：<span className="ekbs-mono">{chunkLabel}</span>
                            </Typography.Text>
                          )}
                        </Space>
                      ),
                      children: <CitationBody citation={citation} onOpenChunk={setPeekId} />,
                    },
                  ]}
                />
              )
            })
          ) : (
            <Typography.Text type="secondary">
              该轮没有引用（拒答、闲聊或未检索到可引用分块）
            </Typography.Text>
          )}
          {contextOnlyIds.length ? (
            <div style={{ marginTop: 12 }}>
              <Typography.Text type="secondary">
                仅进模型上下文、未写入引用（{contextOnlyIds.length}）：
              </Typography.Text>
              <div style={{ marginTop: 6 }}>
                {contextOnlyIds.map((chunkId) => (
                  <Tag
                    key={chunkId}
                    className="ekbs-mono"
                    style={{ cursor: 'pointer' }}
                    onClick={() => setPeekId(chunkId)}
                  >
                    #{chunkId}
                  </Tag>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      ),
    },
    {
      key: 'answer',
      label: (
        <StepLabel
          index={4}
          title="回答"
          tags={
            <>
              {refused ? (
                <Tag color="orange" icon={<WarningOutlined />}>已拒答</Tag>
              ) : (
                <Tag color="success">已作答</Tag>
              )}
              {turn.model ? <Tag>模型 {turn.model}</Tag> : null}
              {wall != null ? <Tag>墙钟 {formatMs(wall)}</Tag> : null}
            </>
          }
        />
      ),
      children: turn.answer ? (
        <AnswerMarkdown text={turn.answer} style={{ marginBottom: 0 }} />
      ) : (
        <Typography.Text type="secondary">该轮无答案文本（拒答或未生成）</Typography.Text>
      ),
    },
  ]

  return (
    <Card
      size="small"
      title={
        <Space size={8} wrap>
          <Typography.Text strong>第 {textOrDash(turn.turn)} 轮</Typography.Text>
          {refused ? (
            <Tag color="red" icon={<WarningOutlined />}>拒答</Tag>
          ) : (
            <Tag color="green">已作答</Tag>
          )}
          {turn.model ? <Tag>{turn.model}</Tag> : null}
          {wall != null ? <Tag>墙钟 {formatMs(wall)}</Tag> : null}
        </Space>
      }
      extra={<Typography.Text type="secondary">{formatTime(turn.createdAt)}</Typography.Text>}
      style={{ marginTop: 12 }}
    >
      <Collapse defaultActiveKey={['timings', 'rewrite', 'retrieve', 'answer']} items={flowItems} />
      <Flex wrap gap={16} style={{ marginTop: 12 }}>
        <Typography.Text type="secondary">
          trace_id：
          {turn.traceId ? (
            <Typography.Text copyable code>
              {turn.traceId}
            </Typography.Text>
          ) : (
            ' -'
          )}
        </Typography.Text>
        {turn.promptTokens != null || turn.completionTokens != null ? (
          <Typography.Text type="secondary">
            token {textOrDash(turn.promptTokens)} / {textOrDash(turn.completionTokens)}
          </Typography.Text>
        ) : null}
      </Flex>
      <ChunkPeekDrawer chunkId={peekId} open={peekId != null} onClose={() => setPeekId(null)} />
    </Card>
  )
}
