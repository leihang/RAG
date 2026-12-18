import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import RewriteTraceCard, { buildRewriteTracePayload } from './RewriteTraceCard'

describe('buildRewriteTracePayload', () => {
  it('空 {} 的 query_rewrite_debug 不挡住 monitor.rewrite', () => {
    const payload = buildRewriteTracePayload(
      {},
      {
        original: '年假',
        rewritten: '年假天数',
        strategy: null,
        prompts: { rewrite_pipeline_system: 'SYS_BODY' },
      },
    )
    expect(payload).not.toBeNull()
    expect(payload?.prompts?.rewrite_pipeline_system).toBe('SYS_BODY')
  })

  it('仅有原文/改写、无 prompts 时仍返回 payload（避免「未采集」）', () => {
    const payload = buildRewriteTracePayload(null, {
      original: '年假',
      rewritten: '年假',
      strategy: null,
      trace: [],
    })
    expect(payload).not.toBeNull()
    expect(payload?.prompts).toBeNull()
  })
})

describe('RewriteTraceCard 提示词展示', () => {
  it('默认展开提示词模板全文', () => {
    render(
      <RewriteTraceCard
        embedded
        payload={{
          strategy: 'llm',
          prompts: {
            rewrite_pipeline_system: 'SYSTEM_REWRITE_PROMPT_BODY',
            rewrite_pipeline_user_template: 'USER_TEMPLATE_BODY',
          },
          trace: [],
        }}
      />,
    )
    expect(screen.getByTestId('rewrite-prompts-section')).toBeInTheDocument()
    expect(screen.getByText(/SYSTEM_REWRITE_PROMPT_BODY/)).toBeInTheDocument()
    expect(screen.getByText(/USER_TEMPLATE_BODY/)).toBeInTheDocument()
  })

  it('轨迹里的 prompt messages 单独成段', () => {
    render(
      <RewriteTraceCard
        embedded
        payload={{
          prompts: { rewrite_pipeline_system: 'SYS' },
          trace: [
            {
              step: 'llm_pipeline_prompt',
              messages: [
                { role: 'system', content: 'live-system' },
                { role: 'user', content: 'live-user-question' },
              ],
            },
          ],
        }}
      />,
    )
    expect(screen.getByTestId('rewrite-live-prompts-section')).toBeInTheDocument()
    expect(screen.getByText(/live-user-question/)).toBeInTheDocument()
  })
})
