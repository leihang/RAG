import { describe, expect, it } from 'vitest'
import { phaseRollups, sumTimingKeys, timingCountsAgainstWall } from './TimingChain'

describe('sumTimingKeys', () => {
  it('检索阶段优先用 retrieve_total，不叠加 embed/rerank', () => {
    const ms = sumTimingKeys(
      { embed: 100, recall: 200, rerank: 300, retrieve_total: 450 },
      ['embed', 'recall', 'rerank', 'expand', 'retrieve_total'],
    )
    expect(ms).toBe(450)
  })

  it('改写阶段有合计时不再加子 LLM 分项', () => {
    const ms = sumTimingKeys(
      {
        session: 5,
        rewrite: 120,
        rewrite_context_llm: 80,
        rewrite_polish: 30,
        query_expand: 10,
      },
      ['session', 'rewrite', 'rewrite_context_llm', 'rewrite_polish', 'query_expand'],
    )
    expect(ms).toBe(125)
  })

  it('生成阶段只用 generate，不把 ttft 再加一遍', () => {
    expect(sumTimingKeys({ generate: 1800, ttft: 400 }, ['generate'])).toBe(1800)
    const rollup = phaseRollups({ wall: 3200, generate: 1800, ttft: 400 })
    const gen = rollup.find((p) => p.key === 'generate')
    expect(gen?.ms).toBe(1800)
  })
})

describe('timingCountsAgainstWall', () => {
  it('有 generate 时 ttft 不参与墙钟占比', () => {
    expect(timingCountsAgainstWall('ttft', { generate: 1, ttft: 1 })).toBe(false)
    expect(timingCountsAgainstWall('generate', { generate: 1, ttft: 1 })).toBe(true)
  })

  it('有 rewrite 合计时子 LLM 分项不参与墙钟占比', () => {
    expect(
      timingCountsAgainstWall('rewrite_polish', { rewrite: 10, rewrite_polish: 8 }),
    ).toBe(false)
  })
})
