/**
 * 概览上的问答区间：轮次、拒答、耗时、引用覆盖，按用户选的日期统计。
 */
import { Card, Col, DatePicker, Row, Space, Typography } from 'antd'
import type { Dayjs } from 'dayjs'
import { formatMs, formatNumber, formatPercent } from '@/utils/format'
import { channelCn, type QaWindowNumbers } from './dashboardData'

const { RangePicker } = DatePicker

export default function QaWindowPanel({
  stats,
  loading,
  range,
  onRange,
}: {
  stats: QaWindowNumbers | null
  loading: boolean
  range: [Dayjs, Dayjs] | null
  onRange: (next: [Dayjs, Dayjs] | null) => void
}) {
  const days = stats?.byDay ?? []
  const maxTurns = days.reduce((max, day) => Math.max(max, day.turns), 0)
  const rangeText = stats?.since && stats?.until ? `${stats.since} 至 ${stats.until}` : '全部时间'

  return (
    <Card
      className="ekbs-qa-window"
      title="问答运行"
      extra={
        <Space wrap>
          <Typography.Text type="secondary">{rangeText}</Typography.Text>
          <RangePicker
            value={range}
            allowClear
            onChange={(values) => {
              if (!values || !values[0] || !values[1]) {
                onRange(null)
                return
              }
              onRange([values[0], values[1]])
            }}
          />
        </Space>
      }
      loading={loading}
    >
      <Row gutter={[12, 12]}>
        <Stat label="问答轮次" value={formatNumber(stats?.turns)} hint={`使用 ${formatNumber(stats?.users)} 人 · 会话 ${formatNumber(stats?.sessions)}`} />
        <Stat
          label="拒答率"
          value={formatPercent(stats?.refusalRate)}
          hint={`拒答 ${formatNumber(stats?.refused)} · 已答 ${formatNumber(stats?.answered)}`}
          danger={(stats?.refused ?? 0) > 0}
        />
        <Stat label="墙钟 P95" value={formatMs(stats?.latency.wallP95)} hint={`P50 ${formatMs(stats?.latency.wallP50)} · 均值 ${formatMs(stats?.latency.wallAvg)}`} />
        <Stat
          label="检索均耗"
          value={formatMs(stats?.latency.retrieveAvg)}
          hint={`精排 ${formatMs(stats?.latency.rerankAvg)} · 生成 ${formatMs(stats?.latency.generateAvg)}`}
        />
        <Stat label="首字 P95" value={formatMs(stats?.latency.ttftP95)} hint={`均值 ${formatMs(stats?.latency.ttftAvg)}`} />
        <Stat
          label="引用覆盖"
          value={formatPercent(stats?.citeRate)}
          hint={`有引用 ${formatNumber(stats?.citedTurns)} 轮 · 进模型 ${formatNumber(stats?.promptAvg)} / 出 ${formatNumber(stats?.completionAvg)} token`}
        />
      </Row>

      <div className="ekbs-qa-window-grid">
        <div>
          <Typography.Text type="secondary">按日轮次</Typography.Text>
          {days.length === 0 ? (
            <Typography.Paragraph type="secondary">这个区间没有用户问答</Typography.Paragraph>
          ) : (
            <div className="ekbs-qa-days" aria-label="按日问答轮次">
              {days.map((day) => (
                <div key={day.day} className="ekbs-qa-day" title={`${day.day} ${day.turns} 轮，拒答 ${day.refused}`}>
                  <span className="ekbs-qa-day-count">{day.turns}</span>
                  <span className="ekbs-qa-day-track">
                    <span
                      className="ekbs-qa-day-bar"
                      style={{ height: `${maxTurns > 0 ? Math.max(8, (day.turns / maxTurns) * 100) : 0}%` }}
                    />
                  </span>
                  <span className="ekbs-qa-day-label">{day.day.slice(5)}</span>
                </div>
              ))}
            </div>
          )}
        </div>
        <div>
          <Typography.Text type="secondary">渠道</Typography.Text>
          {(stats?.byChannel.length ?? 0) === 0 ? (
            <Typography.Paragraph type="secondary">无渠道分布</Typography.Paragraph>
          ) : (
            <ul className="ekbs-qa-channels">
              {stats?.byChannel.map((row) => (
                <li key={row.channel}>
                  <span>{channelCn(row.channel)}</span>
                  <strong>
                    {formatNumber(row.turns)} 轮
                    {row.refused > 0 ? ` · 拒答 ${formatNumber(row.refused)}` : ''}
                  </strong>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <div className="ekbs-qa-window-rank">
        <div>
          <Typography.Text type="secondary">用户检索量</Typography.Text>
          {(stats?.topUsers.length ?? 0) === 0 ? (
            <Typography.Paragraph type="secondary">这个区间没有检索轮次</Typography.Paragraph>
          ) : (
            <ol className="ekbs-qa-rank-list" aria-label="用户检索量排名">
              {stats?.topUsers.map((row, index) => (
                <li key={row.userId}>
                  <span className="ekbs-qa-rank-index">{index + 1}</span>
                  <span className="ekbs-qa-rank-main">
                    <strong>{row.nick || `用户 #${row.userId}`}</strong>
                    {row.deptName ? <em>{row.deptName}</em> : null}
                  </span>
                  <strong className="ekbs-qa-rank-metric">
                    {formatNumber(row.turns)} 次
                    {row.refused > 0 ? ` · 拒答 ${formatNumber(row.refused)}` : ''}
                  </strong>
                </li>
              ))}
            </ol>
          )}
        </div>
        <div>
          <Typography.Text type="secondary">检索热门知识</Typography.Text>
          {(stats?.topDocs.length ?? 0) === 0 ? (
            <Typography.Paragraph type="secondary">这个区间没有被引用的文档</Typography.Paragraph>
          ) : (
            <ol className="ekbs-qa-rank-list" aria-label="检索热门知识">
              {stats?.topDocs.map((row, index) => (
                <li key={row.docId}>
                  <span className="ekbs-qa-rank-index">{index + 1}</span>
                  <span className="ekbs-qa-rank-main">
                    <strong title={row.title}>{row.title}</strong>
                    <em>文档 #{row.docId}</em>
                  </span>
                  <strong className="ekbs-qa-rank-metric">
                    {formatNumber(row.turns)} 轮 · {formatNumber(row.cites)} 次引用
                  </strong>
                </li>
              ))}
            </ol>
          )}
        </div>
      </div>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        拒答按答案正文统计，与问答日志一致。探针渠道不计入。用户检索量只计有召回耗时的轮次；热门知识按答案引用的文档统计。墙钟只统计有墙钟记录的轮次。文档、分片和磁盘仍是当前快照，不随区间变化。
      </Typography.Text>
    </Card>
  )
}

function Stat({
  label,
  value,
  hint,
  danger,
}: {
  label: string
  value: string
  hint: string
  danger?: boolean
}) {
  return (
    <Col xs={24} sm={12} xl={8}>
      <div className={`ekbs-window-stat${danger ? ' is-danger' : ''}`}>
        <span>{label}</span>
        <strong>{value}</strong>
        <em>{hint}</em>
      </div>
    </Col>
  )
}
