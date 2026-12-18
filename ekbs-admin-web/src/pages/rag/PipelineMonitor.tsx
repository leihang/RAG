/**
 * 检索测试台「问答流水」：按用户提问 → 回答的时间顺序折叠展示。
 * 超过 LIST_PREVIEW_LIMIT 的连续列表默认只露前几条，其余可展开。
 */
import { useState, type ReactNode } from 'react'
import { Alert, Button, Collapse, Space, Table, Tag, Tooltip, Typography } from 'antd'
import AnswerMarkdown from '@/components/AnswerMarkdown'
import FigureThumb from '@/components/FigureThumb'
import { formatMs, formatNumber } from '@/utils/format'
import type { Citation, DebugQueryResp, SimulateResp } from '@/api/rag'
import ContextCard from './ContextCard'
import PromptCard from './PromptCard'
import RewriteTraceCard, {
  buildRewriteTracePayload,
  type RewriteTracePayload,
} from './RewriteTraceCard'
import TimingChain, { sumTimingKeys } from './TimingChain'
import StagesPanel from './StagesPanel'
import {
  LIST_PREVIEW_LIMIT,
  faithfulnessBanner,
  parseStages,
  stageSectionKeys,
  mergeAnswerTimings,
  resolveLlmTokenUsage,
  type PipelineMonitorPayload,
  type PipelineRerankChunk,
} from './playgroundData'

const DECISION_TAG: Record<string, { color: string; text: string }> = {
  kept: { color: 'success', text: '进扩展' },
  below_threshold: { color: 'error', text: '低于阈值' },
  over_keep: { color: 'default', text: '超 keep' },
  unknown: { color: 'default', text: '—' },
}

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

function FoldableList<T>({
  items,
  renderItem,
  itemKey,
}: {
  items: T[]
  renderItem: (item: T, index: number) => ReactNode
  itemKey: (item: T, index: number) => string
}) {
  const [expanded, setExpanded] = useState(false)
  if (!items.length) {
    return <Typography.Text type="secondary">（无）</Typography.Text>
  }
  const visible =
    expanded || items.length <= LIST_PREVIEW_LIMIT
      ? items
      : items.slice(0, LIST_PREVIEW_LIMIT)
  return (
    <div>
      {visible.map((item, index) => (
        <div key={itemKey(item, index)}>{renderItem(item, index)}</div>
      ))}
      {items.length > LIST_PREVIEW_LIMIT ? (
        <Typography.Link
          onClick={() => setExpanded((v) => !v)}
          style={{ fontSize: 12, marginTop: 4, display: 'inline-block' }}
        >
          {expanded
            ? '收起'
            : `展开其余 ${items.length - LIST_PREVIEW_LIMIT} 条（共 ${items.length}）`}
        </Typography.Link>
      ) : null}
    </div>
  )
}

function RerankItem({
  row,
  onOpenChunk,
}: {
  row: PipelineRerankChunk
  onOpenChunk?: (chunkId: number) => void
}) {
  const decision = DECISION_TAG[row.decision] ?? DECISION_TAG.unknown
  const title = (
    <Space size={8} wrap>
      <Typography.Text strong>#{row.rank}</Typography.Text>
      {onOpenChunk ? (
        <Typography.Link
          onClick={(e) => {
            e.stopPropagation()
            onOpenChunk(row.chunk_id)
          }}
          className="ekbs-mono"
        >
          chunk {row.chunk_id}
        </Typography.Link>
      ) : (
        <Typography.Text className="ekbs-mono">chunk {row.chunk_id}</Typography.Text>
      )}
      <Tag color={decision.color}>{decision.text}</Tag>
      {row.rerank_score != null ? (
        <Typography.Text type="secondary">{row.rerank_score.toFixed(4)}</Typography.Text>
      ) : null}
      {row.doc_title ? (
        <Typography.Text type="secondary" ellipsis style={{ maxWidth: 280 }}>
          {row.doc_title}
        </Typography.Text>
      ) : null}
    </Space>
  )
  return (
    <Collapse
      size="small"
      style={{ marginBottom: 8 }}
      items={[
        {
          key: String(row.chunk_id),
          label: title,
          children: (
            <div>
              {row.heading_path ? (
                <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>
                  路径：{row.heading_path}
                  {row.chunk_type ? ` · ${row.chunk_type}` : ''}
                </Typography.Paragraph>
              ) : null}
              <Typography.Paragraph style={{ whiteSpace: 'pre-wrap', marginBottom: 0 }}>
                {row.preview || '（无正文预览，可点击 chunk 打开）'}
              </Typography.Paragraph>
            </div>
          ),
        },
      ]}
    />
  )
}

export type PlaygroundResult = DebugQueryResp | SimulateResp

export default function PipelineMonitor({
  monitor,
  result,
  onOpenChunk,
  onRetryQuestion,
}: {
  /** 仅监控摘要时用（兼容旧调用）；有 result 时以 result 为准拼完整流水。 */
  monitor?: PipelineMonitorPayload | null
  result?: PlaygroundResult | null
  onOpenChunk?: (chunkId: number) => void
  onRetryQuestion?: (question: string) => void
}) {
  const payload = result?.pipeline_monitor ?? monitor
  if (!result && !payload?.question && !payload?.answer && !(payload?.rerank_chunks?.length)) {
    return null
  }

  const rewrite = payload?.rewrite
  // 空 `{}` 不能当有调试数据；monitor.rewrite 有原文/改写时也要出卡（提示词可回落）
  const rewriteDebug: RewriteTracePayload | null = buildRewriteTracePayload(
    result?.query_rewrite_debug,
    rewrite,
  )
  const variants = (
    rewrite?.variants ??
    result?.query_rewrite_debug?.sparse_variants ??
    result?.query_rewrite_debug?.variants ??
    []
  ).filter(Boolean)
  const rewritten = rewrite?.rewritten || payload?.question || result?.rewritten_query || ''
  const original = rewrite?.original || payload?.question || result?.query || ''
  const answer = result?.answer ?? payload?.answer ?? ''
  const refused = result?.refused ?? payload?.refused ?? false
  const refusalReason = result?.refusal_reason ?? payload?.refusal_reason ?? ''
  const rerankChunks = payload?.rerank_chunks ?? []
  const keptCount = rerankChunks.filter((r) => r.decision === 'kept').length
  const mergedTimings = mergeAnswerTimings(result, payload)
  const wall = mergedTimings.wall
  const llmTokens = resolveLlmTokenUsage(result, payload)
  let flowStep = 0
  const stepNo = () => {
    flowStep += 1
    return flowStep
  }
  const rewritePhaseMs = sumTimingKeys(mergedTimings, [
    'session',
    'rewrite',
    'rewrite_context_llm',
    'rewrite_polish',
    'query_expand',
  ])
  const retrievePhaseMs = sumTimingKeys(mergedTimings, [
    'embed',
    'recall',
    'rerank',
    'expand',
    'retrieve_total',
  ])
  const generatePhaseMs = sumTimingKeys(mergedTimings, ['generate'])
  const gateText = result?.output_gate_debug?.text as
    | { strip_ratio?: number; stripped_sentences?: string[]; reason?: string }
    | undefined
  const gateNumber = result?.output_gate_debug?.number as
    | { missing_tokens?: string[] }
    | undefined
  const stages = result?.stages ? parseStages(result.stages) : null
  const hasStages = Boolean(stages && stageSectionKeys(stages).length > 0)
  const banner = faithfulnessBanner({
    ok: result?.faithfulness?.ok,
    refused: result?.refused,
    reason: result?.faithfulness?.reason,
    unsupported: result?.faithfulness?.unsupported,
    citedIndices: result?.faithfulness?.cited_indices,
    claimCount: result?.faithfulness?.claims?.length,
  })

  const citations = result?.citations ?? []
  const claims = result?.faithfulness?.claims ?? []
  const [citeExpanded, setCiteExpanded] = useState(false)
  const [claimExpanded, setClaimExpanded] = useState(false)
  const visibleCitations =
    citeExpanded || citations.length <= LIST_PREVIEW_LIMIT
      ? citations
      : citations.slice(0, LIST_PREVIEW_LIMIT)
  const visibleClaims =
    claimExpanded || claims.length <= LIST_PREVIEW_LIMIT
      ? claims
      : claims.slice(0, LIST_PREVIEW_LIMIT)

  const items = [
    {
      key: 'timings',
      label: (
        <StepLabel
          index={stepNo()}
          title="耗时明细表"
          hint={wall != null ? `墙钟 ${formatMs(wall)}` : undefined}
          tags={
            retrievePhaseMs > 0 ? (
              <Tag color="geekblue">检索 {formatMs(retrievePhaseMs)}</Tag>
            ) : null
          }
        />
      ),
      children: <TimingChain timings={mergedTimings} showDetail />,
    },
    {
      key: 'rewrite',
      label: (
        <StepLabel
          index={stepNo()}
          title="查询改写（模型过程）"
          hint={rewritten && rewritten !== original ? rewritten : undefined}
          tags={
            <>
              {rewrite?.history_used || result?.history_used ? (
                <Tag color="blue">已用会话</Tag>
              ) : (
                <Tag>单轮</Tag>
              )}
              {(rewrite?.strategy || rewriteDebug?.strategy) ? (
                <Tag color="purple">{rewrite?.strategy || rewriteDebug?.strategy}</Tag>
              ) : null}
              {rewritePhaseMs > 0 ? <Tag color="cyan">耗时 {formatMs(rewritePhaseMs)}</Tag> : null}
              {!(rewritten && rewritten !== original) ? <Tag>未改写</Tag> : null}
            </>
          }
        />
      ),
      children: (
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          <div>
            <Typography.Text type="secondary">原始问题</Typography.Text>
            <Typography.Paragraph style={{ whiteSpace: 'pre-wrap', marginBottom: 0 }}>
              {original || '—'}
            </Typography.Paragraph>
          </div>
          <div>
            <Typography.Text type="secondary">检索用改写</Typography.Text>
            <Typography.Paragraph style={{ whiteSpace: 'pre-wrap', marginBottom: 0 }}>
              {rewritten || '—'}
            </Typography.Paragraph>
          </div>
          <div>
            <Typography.Text strong style={{ display: 'block', marginBottom: 8 }}>
              改写过程 · 提示词与轨迹
            </Typography.Text>
            <RewriteTraceCard
              embedded
              payload={rewriteDebug}
              rewritePhaseMs={rewritePhaseMs > 0 ? rewritePhaseMs : undefined}
              fallbackQuery={original || rewritten || payload?.question || result?.query || ''}
            />
          </div>
          {variants.length > 1 ? (
            <div>
              <Typography.Text type="secondary">
                改写侧检索变体（sparse / multi_query，{variants.length}）
              </Typography.Text>
              <div style={{ marginTop: 8 }}>
                <FoldableList
                  items={variants}
                  itemKey={(_v, i) => `v-${i}`}
                  renderItem={(v, i) => (
                    <Typography.Paragraph
                      key={`var-${i}`}
                      style={{
                        whiteSpace: 'pre-wrap',
                        marginBottom: 8,
                        padding: '8px 10px',
                        background: 'rgba(0,0,0,0.02)',
                        borderRadius: 6,
                      }}
                    >
                      <Typography.Text type="secondary">变体 {i + 1} · </Typography.Text>
                      {v}
                    </Typography.Paragraph>
                  )}
                />
              </div>
            </div>
          ) : null}
        </Space>
      ),
    },
    ...(hasStages
      ? [
          {
            key: 'stages',
            label: (
              <StepLabel
                index={stepNo()}
                title="检索链路"
                hint="向量 → BM25 → RRF → 精排 → 权限 → 扩展"
                tags={
                  <>
                    {mergedTimings.embed > 0 ? (
                      <Tag>向量 {formatMs(mergedTimings.embed)}</Tag>
                    ) : null}
                    {mergedTimings.recall > 0 ? (
                      <Tag>召回 {formatMs(mergedTimings.recall)}</Tag>
                    ) : null}
                    {mergedTimings.rerank > 0 ? (
                      <Tag>精排 {formatMs(mergedTimings.rerank)}</Tag>
                    ) : null}
                    {mergedTimings.expand > 0 ? (
                      <Tag>扩展 {formatMs(mergedTimings.expand)}</Tag>
                    ) : null}
                    {retrievePhaseMs > 0 ? (
                      <Tag color="geekblue">合计 {formatMs(retrievePhaseMs)}</Tag>
                    ) : null}
                  </>
                }
              />
            ),
            children: (
              <StagesPanel stages={stages!} onOpenChunk={onOpenChunk} />
            ),
          },
        ]
      : []),
    {
      key: 'rerank',
      label: (
        <StepLabel
          index={stepNo()}
          title="精排块预览"
          tags={
            <>
              {retrievePhaseMs > 0 ? (
                <Tag color="geekblue">检索 {formatMs(retrievePhaseMs)}</Tag>
              ) : null}
              <Tag color="cyan">{rerankChunks.length} 条</Tag>
              <Tag color="green">保留 {keptCount}</Tag>
              {payload?.rerank_meta?.min_score != null ? (
                <Typography.Text type="secondary">
                  min={payload.rerank_meta.min_score} ·{' '}
                  {payload.rerank_meta.admit_mode === 'min_score'
                    ? '达标即进'
                    : `keep=${payload.rerank_meta.keep ?? '-'}`}
                </Typography.Text>
              ) : null}
            </>
          }
        />
      ),
      children: rerankChunks.length ? (
        <FoldableList
          items={rerankChunks}
          itemKey={(row) => `${row.rank}-${row.chunk_id}`}
          renderItem={(row) => <RerankItem row={row} onOpenChunk={onOpenChunk} />}
        />
      ) : (
        <Typography.Text type="secondary">本次无精排结果（拒答或未启用）</Typography.Text>
      ),
    },
    ...(result?.context_chunks != null
      ? [
          {
            key: 'context',
            label: (
              <StepLabel
                index={stepNo()}
                title="模型上下文"
                hint={`${result.context_chunks.length} 块 · ${formatNumber(result.context_tokens ?? 0)} tok 资料段`}
              />
            ),
            children: (
              <ContextCard
                embedded
                contextChunks={result.context_chunks}
                contextTokens={result.context_tokens}
                collapsedKeptIds={stages?.expand?.collapsedKeptIds}
                onOpenChunk={onOpenChunk}
              />
            ),
          },
        ]
      : []),
    ...(result?.prompt
      ? [
          {
            key: 'prompt',
            label: (
              <StepLabel
                index={stepNo()}
                title="完整提示词"
                hint={`${result.prompt.messages.length} 条消息 · 进 LLM ${formatNumber(
                  (result.prompt.system_tokens ?? 0) + (result.prompt.user_tokens ?? 0),
                )} tok`}
              />
            ),
            children: <PromptCard embedded prompt={result.prompt} />,
          },
        ]
      : []),
    {
      key: 'answer',
      label: (
        <StepLabel
          index={stepNo()}
          title="回答"
          tags={
            <>
              {refused ? <Tag color="orange">已拒答</Tag> : <Tag color="success">已作答</Tag>}
              {(result?.model || payload?.model) ? (
                <Tag>模型 {result?.model || payload?.model}</Tag>
              ) : null}
              {(result?.intent || payload?.intent) ? (
                <Tag>意图 {result?.intent || payload?.intent}</Tag>
              ) : null}
              {llmTokens.prompt != null ? (
                <Tag color="blue">进 LLM {formatNumber(llmTokens.prompt)} tok</Tag>
              ) : null}
              {llmTokens.completion != null && llmTokens.completion > 0 ? (
                <Tag>输出 {formatNumber(llmTokens.completion)} tok</Tag>
              ) : null}
              {generatePhaseMs > 0 ? (
                <Tag color="cyan">生成 {formatMs(generatePhaseMs)}</Tag>
              ) : null}
              {wall != null ? <Tag>墙钟 {formatMs(wall)}</Tag> : null}
            </>
          }
        />
      ),
      children: (
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          {refused ? (
            <Alert
              type="warning"
              showIcon
              message="已拒答"
              description={
                <>
                  原因：{refusalReason || '（未给原因）'}
                  {(result?.suggested_questions?.length ?? 0) > 0 && onRetryQuestion ? (
                    <div style={{ marginTop: 8 }}>
                      <div>相关示例问：</div>
                      <Space direction="vertical" size={6} style={{ marginTop: 6, display: 'flex' }}>
                        {result!.suggested_questions!.map((q) => (
                          <Button
                            key={q}
                            size="small"
                            block
                            style={{ textAlign: 'left' }}
                            onClick={() => onRetryQuestion(q)}
                          >
                            {q}
                          </Button>
                        ))}
                      </Space>
                    </div>
                  ) : null}
                </>
              }
            />
          ) : null}
          {result?.model_output ? (
            <div>
              <Alert
                type="info"
                showIcon
                message="模型原始输出（分析用）"
                description={
                  <Space direction="vertical" size={4}>
                    {gateText ? (
                      <span>
                        文字门禁：删句比 {typeof gateText.strip_ratio === 'number' ? gateText.strip_ratio.toFixed(2) : '—'}
                        ，剔除 {gateText.stripped_sentences?.length ?? 0} 句
                        {gateText.reason ? `（${gateText.reason}）` : ''}
                      </span>
                    ) : null}
                    {gateNumber?.missing_tokens?.length ? (
                      <span>
                        数字门禁：未在资料中找到 {gateNumber.missing_tokens.slice(0, 8).join('、')}
                        {gateNumber.missing_tokens.length > 8 ? '…' : ''}
                      </span>
                    ) : null}
                  </Space>
                }
                style={{ marginBottom: 8 }}
              />
              <AnswerMarkdown text={result.model_output} empty="（无模型输出）" />
              <Typography.Text type="secondary" style={{ display: 'block', marginTop: 8, fontSize: 12 }}>
                下方为用户可见答复（可能已被门禁替换或附带示例问）
              </Typography.Text>
            </div>
          ) : null}
          <AnswerMarkdown text={answer} empty="（无回答内容）" />
          {result?.numeric ? (
            <Alert
              type={result.numeric.verified ? 'success' : 'warning'}
              showIcon
              message={
                result.mode_used === 'structured_query' || result.mode_used === 'table_rank'
                  ? result.numeric.verified
                    ? `服务端计算结果：${result.numeric.surface ?? result.numeric.value ?? '-'} ${result.numeric.unit ?? ''}`.trim()
                    : result.numeric.reason
                      ? `未出数：${result.numeric.reason}`
                      : '未出数'
                  : result.numeric.verified
                    ? `已通过抄写校验：${result.numeric.value ?? '-'} ${result.numeric.unit ?? ''}`
                    : refusalReason === 'numeric_na'
                      ? '返回 N/A（资料未直接给出该指标）'
                      : '未通过抄写校验'
              }
              description={
                <Space direction="vertical" size={2}>
                  <span>
                    指标：{result.numeric.indicator || '-'}　页码：{result.numeric.page ?? '-'}
                  </span>
                  {result.numeric.scope ? <span>口径：{result.numeric.scope}</span> : null}
                  {result.numeric.quote ? <span>依据片段：{result.numeric.quote}</span> : null}
                </Space>
              }
            />
          ) : null}
        </Space>
      ),
    },
    {
      key: 'cite',
      label: (
        <StepLabel
          index={stepNo()}
          title="引用与核验"
          tags={
            <>
              <Tag>{citations.length} 条引用</Tag>
              {result?.faithfulness ? (
                <Tag color={banner?.type === 'success' ? 'green' : banner?.type === 'warning' ? 'orange' : 'red'}>
                  忠实度
                </Tag>
              ) : null}
            </>
          }
        />
      ),
      children: (
        <Space direction="vertical" size={16} style={{ width: '100%' }}>
          {result?.faithfulness ? (
            <>
              <Alert
                type={banner?.type ?? 'error'}
                showIcon
                message={banner?.message ?? '未通过'}
                description={banner?.detail ?? null}
              />
              {claims.length > 0 ? (
                <>
                  <Table
                    size="small"
                    pagination={false}
                    rowKey={(r) => `${r.text}-${String(r.supported)}`}
                    dataSource={visibleClaims}
                    columns={[
                      { title: 'Claim', dataIndex: 'text', ellipsis: true },
                      {
                        title: '支撑',
                        dataIndex: 'supported',
                        width: 100,
                        render: (ok: boolean) =>
                          ok ? <Tag color="green">supported</Tag> : <Tag color="red">unsupported</Tag>,
                      },
                    ]}
                  />
                  {claims.length > LIST_PREVIEW_LIMIT ? (
                    <Typography.Link
                      onClick={() => setClaimExpanded((v) => !v)}
                      style={{ fontSize: 12 }}
                    >
                      {claimExpanded
                        ? '收起 claim'
                        : `展开其余 ${claims.length - LIST_PREVIEW_LIMIT} 条 claim（共 ${claims.length}）`}
                    </Typography.Link>
                  ) : null}
                </>
              ) : (
                <Typography.Text type="secondary">
                  本答未抽出可核对的数字/量词 claim（无则不算失败）。
                </Typography.Text>
              )}
            </>
          ) : null}

          <Table<Citation>
            rowKey="cite_index"
            size="small"
            pagination={false}
            dataSource={visibleCitations}
            locale={{ emptyText: '无引用（拒答或未命中时正常为空）' }}
            columns={[
              { title: '#', dataIndex: 'cite_index', width: 50 },
              { title: '文档', dataIndex: 'doc_title', ellipsis: true },
              {
                title: 'chunk',
                dataIndex: 'chunk_id',
                width: 100,
                render: (id: number) =>
                  onOpenChunk ? (
                    <Typography.Link onClick={() => onOpenChunk(id)} className="ekbs-mono">
                      {id}
                    </Typography.Link>
                  ) : (
                    <span className="ekbs-mono">{id}</span>
                  ),
              },
              {
                title: '精排来源/类型',
                dataIndex: 'source_chunk_id',
                width: 160,
                render: (source: number | null | undefined, r: Citation) => {
                  if (source == null || source === r.chunk_id) return <Tag>精排块</Tag>
                  return (
                    <Space size={4} wrap>
                      <Tooltip title={`由精排块 #${source} 扩展而来`}>
                        <Tag color="orange">父块上下文</Tag>
                      </Tooltip>
                      {onOpenChunk ? (
                        <Typography.Link onClick={() => onOpenChunk(source)} className="ekbs-mono">
                          ← #{source}
                        </Typography.Link>
                      ) : (
                        <span className="ekbs-mono">← #{source}</span>
                      )}
                    </Space>
                  )
                },
              },
              { title: '页', dataIndex: 'page_from', width: 70, render: (v) => v ?? '-' },
              { title: '标题路径', dataIndex: 'heading_path', ellipsis: true },
              {
                title: '图',
                dataIndex: 'figure_id',
                width: 90,
                render: (_: unknown, r: Citation) =>
                  r.figure_id || r.image_path ? (
                    <FigureThumb
                      chunkId={r.chunk_id}
                      title={r.figure_id || r.image_path || undefined}
                      size={56}
                    />
                  ) : (
                    '-'
                  ),
              },
            ]}
          />
          {citations.length > LIST_PREVIEW_LIMIT ? (
            <Typography.Link onClick={() => setCiteExpanded((v) => !v)} style={{ fontSize: 12 }}>
              {citeExpanded
                ? '收起引用'
                : `展开其余 ${citations.length - LIST_PREVIEW_LIMIT} 条引用（共 ${citations.length}）`}
            </Typography.Link>
          ) : null}

          {(result?.figure_attachments?.length ?? 0) > 0 ? (
            <div>
              <Typography.Text type="secondary">
                回源图片（{result!.figure_attachments!.length}）
              </Typography.Text>
              <Space size={12} wrap style={{ marginTop: 8 }}>
                {result!.figure_attachments!.map((fig) => (
                  <div
                    key={`${fig.chunk_id}-${fig.image_path || fig.figure_id || ''}`}
                    style={{ textAlign: 'center' }}
                  >
                    <FigureThumb
                      chunkId={fig.chunk_id}
                      title={fig.figure_id || fig.doc_title || undefined}
                      size={120}
                    />
                    <div style={{ marginTop: 4, maxWidth: 120 }}>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        #{fig.chunk_id}
                      </Typography.Text>
                    </div>
                  </div>
                ))}
              </Space>
            </div>
          ) : null}
        </Space>
      ),
    },
  ]

  return (
    <div style={{ marginTop: 4 }}>
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          marginBottom: 10,
          gap: 12,
          flexWrap: 'wrap',
        }}
      >
        <div>
          <Typography.Title level={5} style={{ margin: 0 }}>
            问答流水
          </Typography.Title>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            耗时在第一节；下面按改写→检索→进 LLM→出答展开
          </Typography.Text>
        </div>
        <Space size={6} wrap>
          {payload?.cache_hit ? <Tag color="gold">答案缓存</Tag> : null}
          {(result?.mode_used || payload?.mode_used) ? (
            <Tag>{result?.mode_used || payload?.mode_used}</Tag>
          ) : null}
          {wall != null ? <Tag>墙钟 {formatMs(wall)}</Tag> : null}
          {rewritePhaseMs > 0 ? <Tag color="purple">改写 {formatMs(rewritePhaseMs)}</Tag> : null}
          {retrievePhaseMs > 0 ? <Tag color="geekblue">检索 {formatMs(retrievePhaseMs)}</Tag> : null}
          {generatePhaseMs > 0 ? <Tag color="blue">生成 {formatMs(generatePhaseMs)}</Tag> : null}
          {llmTokens.prompt != null ? (
            <Tag color="blue">进 LLM {formatNumber(llmTokens.prompt)} tok</Tag>
          ) : null}
          {llmTokens.completion != null && llmTokens.completion > 0 ? (
            <Tag>输出 {formatNumber(llmTokens.completion)} tok</Tag>
          ) : null}
        </Space>
      </div>
      <Collapse
        accordion={false}
        defaultActiveKey={['timings', 'rewrite', 'answer']}
        items={items}
        style={{
          background: 'transparent',
          borderRadius: 8,
        }}
      />
    </div>
  )
}
