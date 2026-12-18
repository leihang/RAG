import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import PipelineMonitor from './PipelineMonitor'
import type { PipelineMonitorPayload } from './playgroundData'

const SAMPLE: PipelineMonitorPayload = {
  question: '年假有多少天',
  rewrite: {
    original: '年假有多少天',
    rewritten: '员工年假天数规定',
    history_used: false,
    variants: ['员工年假天数规定', '带薪年休假天数'],
    strategy: 'heuristic',
    prompts: {
      rewrite_pipeline_system: 'TEST_REWRITE_SYSTEM',
      rewrite_pipeline_user_template: 'TEST_REWRITE_USER',
    },
  },
  rerank_chunks: [
    {
      rank: 1,
      chunk_id: 101,
      rerank_score: 0.88,
      doc_title: '休假制度',
      heading_path: '第三章 / 年假',
      chunk_type: 'child',
      preview: '员工连续工作满一年享有年假……',
      decision: 'kept',
    },
    {
      rank: 2,
      chunk_id: 102,
      rerank_score: 0.4,
      doc_title: '其它',
      heading_path: '',
      chunk_type: 'child',
      preview: '无关段落',
      decision: 'below_threshold',
    },
  ],
  rerank_meta: { enabled: true, keep: 5, min_score: 0.65, count: 2 },
  answer: '根据制度，年假为 5 天。[1]',
  refused: false,
  model: 'mock-llm',
  intent: 'factual',
  mode_used: 'prose',
  timings_ms: {
    wall: 2100,
    rewrite: 12,
    embed: 40,
    recall: 80,
    rerank: 120,
    expand: 5,
    retrieve_total: 245,
    generate: 800,
    ttft: 320,
  },
  prompt_tokens: 100,
  completion_tokens: 50,
}

describe('PipelineMonitor 问答流水', () => {
  it('无数据时不渲染', () => {
    const { container } = render(<PipelineMonitor monitor={null} />)
    expect(container.firstChild).toBeNull()
  })

  it('按提问→回答顺序展示折叠段', () => {
    render(<PipelineMonitor monitor={SAMPLE} />)
    expect(screen.getByText('问答流水')).toBeInTheDocument()
    expect(screen.getAllByText(/查询改写/).length).toBeGreaterThan(0)
    expect(screen.getByText('精排块预览')).toBeInTheDocument()
    expect(screen.getByText('耗时明细表')).toBeInTheDocument()
    expect(screen.getAllByText(/检索\s+245\s*ms/).length).toBeGreaterThan(0)
    expect(screen.getByText('回答')).toBeInTheDocument()
    expect(screen.getByText('引用与核验')).toBeInTheDocument()
    expect(screen.getAllByText('员工年假天数规定').length).toBeGreaterThan(0)
    expect(screen.getByTestId('rewrite-prompts-section')).toBeInTheDocument()
    expect(screen.getByText(/TEST_REWRITE_SYSTEM/)).toBeInTheDocument()
    expect(screen.queryByText(/未采集改写调试数据/)).not.toBeInTheDocument()
    // 精排默认折叠：点开后再看 chunk
    fireEvent.click(screen.getByText('精排块预览'))
    expect(screen.getByText(/chunk 101/)).toBeInTheDocument()
    expect(screen.getAllByText(/根据制度，年假为 5 天/).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/生成\s+800\s*ms/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/生成\s+1\.12\s*s/)).not.toBeInTheDocument()
  })

  it('空 query_rewrite_debug {} + monitor 有 prompts 时仍展示模板', () => {
    render(
      <PipelineMonitor
        result={{
          query: '年假有多少天',
          answer: '年假 5 天',
          refused: false,
          query_rewrite_debug: {},
          pipeline_monitor: SAMPLE,
        } as never}
      />,
    )
    expect(screen.getByText(/TEST_REWRITE_SYSTEM/)).toBeInTheDocument()
    expect(screen.queryByText(/未采集改写调试数据/)).not.toBeInTheDocument()
  })

  it('完整 result 时插入检索链路与上下文', () => {
    render(
      <PipelineMonitor
        result={{
          query: '年假有多少天',
          answer: '年假 5 天[1]',
          refused: false,
          citations: [
            {
              cite_index: 1,
              chunk_id: 101,
              doc_title: '休假制度',
              heading_path: '年假',
              page_from: 1,
              source_chunk_id: 101,
            },
          ],
          stages: {
            dense: { requested_top_k: 30, per_shard: [], merged_chunk_ids: [] },
          },
          context_chunks: [
            {
              index: 1,
              chunk_id: 101,
              chunk_type: 'child',
              cited: true,
              token_count: 20,
              source_chunk_id: 101,
            },
          ],
          pipeline_monitor: SAMPLE,
        } as never}
      />,
    )
    expect(screen.getByText('检索链路')).toBeInTheDocument()
    expect(screen.getAllByText(/向量\s+40\s*ms/).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/召回\s+80\s*ms/).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/精排\s+120\s*ms/).length).toBeGreaterThan(0)
    expect(screen.getByText('模型上下文')).toBeInTheDocument()
  })

  it('拒答打标', () => {
    render(
      <PipelineMonitor
        monitor={{
          ...SAMPLE,
          refused: true,
          refusal_reason: 'below_threshold',
          answer: '未找到可靠依据。',
        }}
      />,
    )
    expect(screen.getAllByText('已拒答').length).toBeGreaterThan(0)
    expect(screen.getByText(/原因：below_threshold/)).toBeInTheDocument()
  })

  it('超过 5 条精排默认折叠', () => {
    const many = Array.from({ length: 7 }, (_, i) => ({
      rank: i + 1,
      chunk_id: 200 + i,
      rerank_score: 0.9 - i * 0.05,
      doc_title: `文档${i}`,
      heading_path: '',
      chunk_type: 'child',
      preview: `预览${i}`,
      decision: i < 3 ? 'kept' : 'over_keep',
    }))
    render(<PipelineMonitor monitor={{ ...SAMPLE, rerank_chunks: many }} />)
    // 展开精排面板
    fireEvent.click(screen.getByText('精排块预览'))
    expect(screen.getByText(/chunk 200/)).toBeInTheDocument()
    expect(screen.queryByText(/chunk 205/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByText(/展开其余 2 条/))
    expect(screen.getByText(/chunk 205/)).toBeInTheDocument()
  })
})
