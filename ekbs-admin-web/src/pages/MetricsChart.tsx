import { formatNumber } from '@/utils/format'
import { metricsToBars } from './dashboardData'

/**
 * 指标包含字节、计数、比率、秒数等不同量纲；共用一根坐标轴既不可读，也会压扁多数指标。
 * 这里保留全部最新值，用紧凑清单呈现，不补零、不估算。
 */
export default function MetricsChart({ metrics }: { metrics: Record<string, number> }) {
  const bars = metricsToBars(metrics)
  if (bars.length === 0) return null

  return (
    <div className="ekbs-metric-list" aria-label="运行指标列表">
      {bars.map((bar, index) => (
        <div className="ekbs-metric-item" key={`${bar.name}-${index}`}>
          <span title={bar.name}>{bar.name}</span>
          <strong className="ekbs-mono">{formatNumber(bar.value)}</strong>
        </div>
      ))}
    </div>
  )
}
