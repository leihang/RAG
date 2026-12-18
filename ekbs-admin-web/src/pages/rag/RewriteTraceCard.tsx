/**
 * 查询改写轨迹：完整提示词模板（默认展开可见）+ 每次模型调用的 messages / 输出。
 */
import { Fragment, useEffect, useState } from 'react'
import { Alert, Collapse, Tag, Typography } from 'antd'
import { debugRewrite } from '@/api/rag'
import { formatMs } from '@/utils/format'

export interface RewriteTraceStep {
  step: string
  messages?: { role: string; content: string }[]
  model_output?: string
  rule?: string
  strategy?: string
  [key: string]: unknown
}

export interface RewritePrompts {
  rewrite_pipeline_system?: string
  rewrite_pipeline_user_template?: string
  /** @deprecated 旧多模板字段，兼容历史调试包 */
  meta_judge_system?: string
  meta_judge_user_template?: string
  context_rewrite_system?: string
  context_rewrite_user_template?: string
  polish_system?: string
  expand_prompt_template?: string
  query_invariant_rules?: string
  configured_strategy?: string
}

export interface RewriteTracePayload {
  strategy?: string | null
  intent?: string | null
  trace?: RewriteTraceStep[] | null
  prompts?: RewritePrompts | null
  timings_ms?: Record<string, number> | null
}

/** 非空 prompts 对象（至少有一个模板字段有正文）。 */
export function promptsHaveBody(prompts?: RewritePrompts | null): boolean {
  if (!prompts) return false
  return Boolean(
    prompts.rewrite_pipeline_system?.trim() ||
      prompts.rewrite_pipeline_user_template?.trim() ||
      prompts.meta_judge_system?.trim() ||
      prompts.context_rewrite_system?.trim() ||
      prompts.polish_system?.trim() ||
      prompts.expand_prompt_template?.trim() ||
      prompts.query_invariant_rules?.trim(),
  )
}

function nonemptyPrompts(prompts?: RewritePrompts | Record<string, string> | null): RewritePrompts | null {
  if (!prompts || typeof prompts !== 'object') return null
  if (Object.keys(prompts).length === 0) return null
  return prompts as RewritePrompts
}

/**
 * 合并 ``query_rewrite_debug`` 与 ``pipeline_monitor.rewrite``。
 * 空对象 ``{}`` 视为无数据；只要任一侧有改写字段就返回 payload（避免误显示「未采集」）。
 */
export function buildRewriteTracePayload(
  fromResult?: RewriteTracePayload | Record<string, unknown> | null,
  fromMonitor?: RewriteTracePayload | Record<string, unknown> | null,
): RewriteTracePayload | null {
  const result = fromResult && typeof fromResult === 'object' ? fromResult : null
  const monitor = fromMonitor && typeof fromMonitor === 'object' ? fromMonitor : null
  if (!result && !monitor) return null

  const resultPrompts = nonemptyPrompts(
    (result as { prompts?: RewritePrompts | null } | null)?.prompts,
  )
  const monitorPrompts = nonemptyPrompts(
    (monitor as { prompts?: RewritePrompts | null } | null)?.prompts,
  )
  const prompts = promptsHaveBody(resultPrompts)
    ? resultPrompts
    : promptsHaveBody(monitorPrompts)
      ? monitorPrompts
      : resultPrompts ?? monitorPrompts

  const resultTrace = (result as { trace?: RewriteTraceStep[] | null } | null)?.trace
  const monitorTrace = (monitor as { trace?: RewriteTraceStep[] | null } | null)?.trace
  const trace =
    Array.isArray(resultTrace) && resultTrace.length
      ? resultTrace
      : Array.isArray(monitorTrace)
        ? monitorTrace
        : []

  const strategy =
    (result as { strategy?: string | null } | null)?.strategy ??
    (monitor as { strategy?: string | null } | null)?.strategy ??
    null
  const intent =
    (result as { intent?: string | null } | null)?.intent ??
    (monitor as { intent?: string | null } | null)?.intent ??
    null
  const timings_ms =
    (result as { timings_ms?: Record<string, number> | null } | null)?.timings_ms ??
    (monitor as { timings_ms?: Record<string, number> | null } | null)?.timings_ms ??
    null

  const original =
    (result as { original?: string } | null)?.original ||
    (monitor as { original?: string } | null)?.original
  const rewritten =
    (result as { rewritten?: string } | null)?.rewritten ||
    (monitor as { rewritten?: string } | null)?.rewritten

  // 两侧都是空壳（如 query_rewrite_debug: {}）→ 未采集
  if (
    !promptsHaveBody(prompts) &&
    !(trace && trace.length) &&
    !strategy &&
    !intent &&
    !original &&
    !rewritten
  ) {
    return null
  }

  return {
    strategy,
    intent,
    trace,
    prompts: prompts ?? null,
    timings_ms,
  }
}

const STEP_LABEL: Record<string, string> = {
  config: '策略与配置',
  llm_pipeline_prompt: '查询改写 · 模型提示词',
  llm_pipeline_response: '查询改写 · 模型输出',
  llm_pipeline_candidate: '查询改写 · 候选',
  llm_pipeline_accept: '查询改写 · 采纳',
  llm_pipeline_reject: '查询改写 · 规则拒绝',
  llm_pipeline_fallback: '查询改写 · 回落',
  llm_pipeline_error: '查询改写 · 调用失败',
  llm_pipeline_variants: '查询改写 · 采纳扩写变体',
  llm_pipeline_variants_empty: '查询改写 · 扩写变体未过闸',
  llm_meta: '判为寒暄/求助 · 不改写不扩写',
  llm_passthrough: '跳过模型改写',
  llm_passthrough_self_contained: '自包含问句 · 跳过 LLM 改写（旧）',
  heuristic_merge: '启发式合并',
  heuristic_passthrough: '启发式直通',
  llm_expand_skip: '跳过二次扩写',
  finalize: '最终检索串',
}

function renderValue(value: unknown): string {
  if (value == null) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function PromptBlock({ title, content }: { title: string; content?: string }) {
  if (!content?.trim()) return null
  return (
    <div style={{ marginBottom: 12 }}>
      <Typography.Text strong style={{ fontSize: 12 }}>
        {title}
      </Typography.Text>
      <pre
        className="ekbs-mono"
        data-testid="rewrite-prompt-block"
        style={{
          whiteSpace: 'pre-wrap',
          wordBreak: 'break-word',
          margin: '6px 0 0',
          padding: '10px 12px',
          background: 'rgba(0,0,0,0.03)',
          borderRadius: 6,
          fontSize: 12,
          lineHeight: 1.55,
          maxHeight: 480,
          overflow: 'auto',
          border: '1px solid rgba(0,0,0,0.06)',
        }}
      >
        {content}
      </pre>
    </div>
  )
}

function StepBody({ row }: { row: RewriteTraceStep }) {
  const messages = row.messages
  return (
    <div style={{ fontSize: 12 }}>
      {Object.entries(row)
        .filter(([k]) => k !== 'step' && k !== 'messages')
        .map(([k, v]) => (
          <Fragment key={k}>
            <Typography.Text type="secondary">{k}：</Typography.Text>
            <Typography.Paragraph
              style={{ whiteSpace: 'pre-wrap', marginBottom: 8, marginTop: 2 }}
              className="ekbs-mono"
            >
              {renderValue(v)}
            </Typography.Paragraph>
          </Fragment>
        ))}
      {messages?.length ? (
        <div>
          <Typography.Text type="secondary">本轮实际发给模型的 messages：</Typography.Text>
          {messages.map((m, i) => (
            <pre
              key={`m-${i}`}
              className="ekbs-mono"
              data-testid="rewrite-trace-message"
              style={{
                whiteSpace: 'pre-wrap',
                wordBreak: 'break-word',
                margin: '6px 0',
                padding: '8px 10px',
                background: 'rgba(0,0,0,0.03)',
                borderRadius: 6,
              }}
            >
              {`[${m.role}]\n${m.content}`}
            </pre>
          ))}
        </div>
      ) : null}
    </div>
  )
}

export default function RewriteTraceCard({
  payload,
  embedded = false,
  /** 缺 prompts 时用此问句调 /rag/debug/rewrite 补拉模板（旧 session 缓存常见） */
  fallbackQuery,
  /** 与 pipeline_timings 改写阶段对齐的耗时（优先于 query_rewrite_debug.timings_ms.total） */
  rewritePhaseMs,
}: {
  payload?: RewriteTracePayload | null
  embedded?: boolean
  fallbackQuery?: string
  rewritePhaseMs?: number
}) {
  const [traceOpen, setTraceOpen] = useState<string | string[]>([])
  const [fetchedPrompts, setFetchedPrompts] = useState<RewritePrompts | null>(null)
  const [fetchError, setFetchError] = useState<string | null>(null)
  const trace = payload?.trace ?? []
  const prompts = promptsHaveBody(payload?.prompts) ? payload?.prompts : fetchedPrompts
  const timings = payload?.timings_ms ?? {}

  const hasPrompts = promptsHaveBody(prompts)

  useEffect(() => {
    if (promptsHaveBody(payload?.prompts)) {
      setFetchedPrompts(null)
      setFetchError(null)
      return
    }
    const q = (fallbackQuery || '').trim()
    if (!q) return
    let cancelled = false
    setFetchError(null)
    void debugRewrite({ query: q })
      .then((body) => {
        if (cancelled) return
        const next = (body as { prompts?: RewritePrompts }).prompts
        if (promptsHaveBody(next)) setFetchedPrompts(next!)
        else setFetchError('改写接口未返回提示词模板')
      })
      .catch((err: unknown) => {
        if (cancelled) return
        setFetchError(err instanceof Error ? err.message : '补拉提示词失败')
      })
    return () => {
      cancelled = true
    }
  }, [payload?.prompts, fallbackQuery])

  const timingTags = (
    <div style={{ marginBottom: 8 }}>
      {payload?.strategy ? <Tag>策略 {payload.strategy}</Tag> : null}
      {payload?.intent ? <Tag>意图 {payload.intent}</Tag> : null}
      {prompts?.configured_strategy ? <Tag>配置 {prompts.configured_strategy}</Tag> : null}
      {rewritePhaseMs != null && rewritePhaseMs > 0 ? (
        <Tag color="purple">改写合计 {formatMs(rewritePhaseMs)}</Tag>
      ) : typeof timings.total === 'number' && timings.total > 0 ? (
        <Tag color="purple">改写合计 {formatMs(timings.total)}</Tag>
      ) : null}
      {typeof timings.rewrite_context_llm === 'number' && timings.rewrite_context_llm > 0 ? (
        <Tag>多轮 LLM {formatMs(timings.rewrite_context_llm)}</Tag>
      ) : null}
      {typeof timings.rewrite_polish === 'number' && timings.rewrite_polish > 0 ? (
        <Tag>润色 LLM {formatMs(timings.rewrite_polish)}</Tag>
      ) : null}
      {typeof timings.query_expand === 'number' && timings.query_expand > 0 ? (
        <Tag>扩写 LLM {formatMs(timings.query_expand)}</Tag>
      ) : null}
    </div>
  )

  const promptsSection = (
    <div data-testid="rewrite-prompts-section">
      <Typography.Title level={5} style={{ marginTop: 0, marginBottom: 8, fontSize: 14 }}>
        提示词模板（配置）
      </Typography.Title>
      <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 12 }}>
        改写阶段只有这一份 system 模板（判定 + 改写 + 扩写一次完成）。实际发给模型的 messages 见下方轨迹。
      </Typography.Paragraph>
      {hasPrompts ? (
        <>
          {fetchedPrompts && !promptsHaveBody(payload?.prompts) ? (
            <Alert
              type="info"
              showIcon
              message="提示词模板已由改写接口补拉（本次问答响应里没有带上）"
              style={{ marginBottom: 12 }}
            />
          ) : null}
          <PromptBlock title="查询改写 · system（唯一模板）" content={prompts?.rewrite_pipeline_system} />
          <PromptBlock
            title="查询改写 · user 模板（代码固定，占位 {'{history}'} {'{question}'}）"
            content={prompts?.rewrite_pipeline_user_template}
          />
          {/* 兼容旧调试包 */}
          <PromptBlock title="（旧）寒暄判官 · system" content={prompts?.meta_judge_system} />
          <PromptBlock title="（旧）多轮改写 · system" content={prompts?.context_rewrite_system} />
          <PromptBlock title="（旧）单轮润色 · system" content={prompts?.polish_system} />
          <PromptBlock title="（旧）扩写模板" content={prompts?.expand_prompt_template} />
        </>
      ) : (
        <Alert
          type="warning"
          showIcon
          message={fetchError ? `提示词未就绪：${fetchError}` : '正在补拉提示词模板…'}
          description="请确认点过「检索并生成」，或硬刷新后再试一次。也可单独调 /rag/debug/rewrite。"
          style={{ marginBottom: 12 }}
        />
      )}
    </div>
  )

  const promptSteps = trace.filter((row) => row.step.includes('prompt') && row.messages?.length)
  const livePromptsSection =
    promptSteps.length > 0 ? (
      <div style={{ marginTop: 16 }} data-testid="rewrite-live-prompts-section">
        <Typography.Title level={5} style={{ marginBottom: 8, fontSize: 14 }}>
          本次实际发给模型的提示词
        </Typography.Title>
        {promptSteps.map((row, index) => (
          <div key={`live-${row.step}-${index}`} style={{ marginBottom: 12 }}>
            <Tag color="blue">{STEP_LABEL[row.step] ?? row.step}</Tag>
            <StepBody row={row} />
          </div>
        ))}
      </div>
    ) : null

  const traceSection = (
    <div style={{ marginTop: 16 }}>
      <Typography.Title level={5} style={{ marginBottom: 8, fontSize: 14 }}>
        执行轨迹（{trace.length}）
      </Typography.Title>
      {trace.length ? (
        <Collapse
          accordion={false}
          size="small"
          activeKey={traceOpen}
          onChange={(keys) => setTraceOpen(keys)}
          items={trace.map((row, index) => ({
            key: `${row.step}-${index}`,
            label: (
              <span>
                {STEP_LABEL[row.step] ?? row.step}
                {row.rule ? (
                  <Tag style={{ marginLeft: 8 }} color="orange">
                    {String(row.rule)}
                  </Tag>
                ) : null}
                {row.messages?.length ? <Tag style={{ marginLeft: 8 }}>含 messages</Tag> : null}
              </span>
            ),
            children: <StepBody row={row} />,
          }))}
        />
      ) : (
        <Typography.Text type="secondary">
          本次未产生逐步轨迹（常见于启发式直通、未调用 LLM）。提示词模板仍以上方为准。
        </Typography.Text>
      )}
    </div>
  )

  // 有 fallbackQuery 时允许先渲染 prompts 区并补拉，避免误显示「未采集」
  if (!payload && !hasPrompts && !trace.length && !(fallbackQuery || '').trim()) {
    const empty = (
      <Typography.Text type="secondary">
        未采集改写调试数据。请用检索测试台点「检索并生成」，不要只看旧缓存页。
      </Typography.Text>
    )
    return embedded ? empty : <div>{empty}</div>
  }

  const body = (
    <div>
      {timingTags}
      {promptsSection}
      {livePromptsSection}
      {traceSection}
    </div>
  )

  return embedded ? body : <div>{body}</div>
}
