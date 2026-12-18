/**
 * 提问 → 出答：按阶段顺序展示耗时（墙钟为 100% 参照）。
 */
import { Fragment } from 'react'
import { Progress, Typography } from 'antd'
import { formatMs } from '@/utils/format'
import { timingRows, type TimingRow } from './playgroundData'

export interface PhaseRollup {
  key: string
  label: string
  ms: number
  stepKeys: string[]
}

/** 与后端 pipeline_timings_ms 对齐的阶段汇总（折叠页眉旁注 + 时间轴）。 */
export const TIMING_PHASE_ROLLUPS: PhaseRollup[] = [
  {
    key: 'rewrite',
    label: '查询改写',
    ms: 0,
    stepKeys: ['session', 'rewrite', 'rewrite_context_llm', 'rewrite_polish', 'query_expand'],
  },
  {
    key: 'retrieve',
    label: '检索',
    ms: 0,
    stepKeys: ['embed', 'recall', 'rerank', 'expand', 'retrieve_total'],
  },
  {
    key: 'generate',
    label: '答案生成',
    ms: 0,
    // ttft 是 generate 内的首字时延，不能与 generate 相加
    stepKeys: ['generate'],
  },
  {
    key: 'post',
    label: '门禁与收尾',
    ms: 0,
    stepKeys: ['output_gate'],
  },
]

const REWRITE_BREAKDOWN_KEYS = new Set([
  'rewrite_context_llm',
  'rewrite_polish',
  'query_expand',
])
const RETRIEVE_BREAKDOWN_KEYS = new Set(['embed', 'recall', 'rerank', 'expand', 'total'])

/** 分项相对墙钟的占比：子项已含在合计里时不重复占满进度条。 */
export function timingCountsAgainstWall(
  key: string,
  timings: Record<string, number> | undefined | null,
): boolean {
  if (!timings || key === 'wall') return false
  if (key === 'ttft' && (timings.generate ?? 0) > 0) return false
  if (REWRITE_BREAKDOWN_KEYS.has(key) && (timings.rewrite ?? 0) > 0) return false
  if (RETRIEVE_BREAKDOWN_KEYS.has(key) && (timings.retrieve_total ?? 0) > 0) return false
  if (key === 'total' && (timings.retrieve_total ?? 0) > 0) return false
  if (key === 'generate_ms' && (timings.generate ?? 0) > 0) return false
  if (key === 'total_request' && (timings.wall ?? 0) > 0) return false
  return true
}

export function sumTimingKeys(timings: Record<string, number>, keys: string[]): number {
  if (keys.includes('retrieve_total')) {
    const total = timings.retrieve_total
    if (typeof total === 'number' && total > 0) {
      return total
    }
  }
  const wantsRewriteRollup = keys.includes('rewrite') || keys.some((k) => REWRITE_BREAKDOWN_KEYS.has(k))
  if (wantsRewriteRollup) {
    const session = typeof timings.session === 'number' ? timings.session : 0
    const rewrite = timings.rewrite
    if (typeof rewrite === 'number' && rewrite > 0) {
      return session + rewrite
    }
    return keys.reduce((acc, key) => {
      if (key === 'rewrite') return acc
      return acc + (typeof timings[key] === 'number' ? timings[key] : 0)
    }, 0)
  }
  if (keys.length === 1 && keys[0] === 'generate') {
    return typeof timings.generate === 'number' ? timings.generate : 0
  }
  return keys.reduce((acc, key) => {
    if (key === 'retrieve_total') return acc
    return acc + (typeof timings[key] === 'number' ? timings[key] : 0)
  }, 0)
}

export function phaseRollups(timings: Record<string, number> | undefined | null): PhaseRollup[] {
  if (!timings) return []
  return TIMING_PHASE_ROLLUPS.map((phase) => ({
    ...phase,
    ms: sumTimingKeys(timings, phase.stepKeys),
  })).filter((p) => p.ms > 0)
}

export default function TimingChain({
  timings,
  showDetail = true,
}: {
  timings?: Record<string, number> | null
  showDetail?: boolean
}) {
  const rows = timingRows(timings)
  const wall = typeof timings?.wall === 'number' && timings.wall > 0 ? timings.wall : 0
  const phases = phaseRollups(timings)
  const phasedMs = phases.reduce((sum, phase) => sum + phase.ms, 0)
  const untaggedWallMs = wall > 0 && phasedMs > 0 ? Math.max(0, wall - phasedMs) : 0

  if (!rows.length) {
    return (
      <Typography.Text type="secondary">
        无耗时数据（请用完整问答 debug/query；命中答案缓存时部分阶段为 0）。
      </Typography.Text>
    )
  }

  return (
    <Fragment>
      {phases.length ? (
        <div style={{ marginBottom: 16 }}>
          <Typography.Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 8 }}>
            阶段汇总（提问 → 改写 → 检索 → 生成 → 出答）
          </Typography.Text>
          {phases.map((phase) => (
            <div key={phase.key} style={{ marginBottom: 8 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 2 }}>
                <Typography.Text>{phase.label}</Typography.Text>
                <Typography.Text className="ekbs-mono" type="secondary">
                  {formatMs(phase.ms)}
                  {wall > 0 ? ` · ${((phase.ms / wall) * 100).toFixed(0)}%` : ''}
                </Typography.Text>
              </div>
              <Progress
                percent={wall > 0 ? Math.min(100, (phase.ms / wall) * 100) : 0}
                showInfo={false}
                size="small"
                strokeColor="#722ed1"
              />
            </div>
          ))}
          {wall > 0 ? (
            <div style={{ marginTop: 8 }}>
              <Typography.Text strong>端到端墙钟 </Typography.Text>
              <Typography.Text className="ekbs-mono">{formatMs(wall)}</Typography.Text>
              {untaggedWallMs >= 100 ? (
                <Typography.Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 4 }}>
                  已打点合计 {formatMs(phasedMs)}；其余 {formatMs(untaggedWallMs)} 为未单计阶段或间隙（各阶段占比相对墙钟，相加不必等于 100%）。
                </Typography.Text>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
      {showDetail ? (
        <div>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            分项明细
          </Typography.Text>
          {rows.map((row: TimingRow) => (
            <div key={row.key} style={{ marginTop: 6 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <Typography.Text style={{ fontSize: 12 }}>{row.label}</Typography.Text>
                <Typography.Text className="ekbs-mono" style={{ fontSize: 12 }}>
                  {formatMs(row.ms)}
                </Typography.Text>
              </div>
              {wall > 0 && timingCountsAgainstWall(row.key, timings) ? (
                <Progress
                  percent={Math.min(100, (row.ms / wall) * 100)}
                  showInfo={false}
                  size="small"
                />
              ) : null}
            </div>
          ))}
        </div>
      ) : null}
    </Fragment>
  )
}
