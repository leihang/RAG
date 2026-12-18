/**
 * 检索调试台「完整提示词」卡：把**真正发给大模型的 messages** 逐字摆出来。
 *
 * 为什么单独一张卡：
 * - 「模型上下文」只给"用了哪几块"的元数据（chunk_id / token / 是否被引用），
 *   看不到系统提示词长什么样、资料段是怎么拼进去的、编号顺序对不对；
 * - 排查"模型为什么这么答""到底有没有看到那段话"时，必须能对照**原文**。
 *
 * 数据来源：后端 `POST /rag/debug/query` 的 `prompt` 字段，是 `generate()` 里
 * 构造 messages 时的**同一份快照**（不是事后重建，避免漂移）。
 *
 * 优雅降级：`prompt` 为 `null`/`undefined` 时（旧后端 / 命中缓存的答案）显示一行说明，
 * 不假装有内容。
 */
import { useState } from 'react'
import { Alert, Button, Card, Space, Tabs, Tag, Tooltip, Typography, message } from 'antd'
import { CopyOutlined } from '@ant-design/icons'
import { formatNumber } from '@/utils/format'
import type { PromptPayload } from '@/api/rag'

export interface PromptCardProps {
  /** 后端 `prompt`；`null`/`undefined` = 本次未采集（旧后端或缓存命中） */
  prompt?: PromptPayload | null
  /** 嵌进问答流水折叠面板时去掉外层 Card，避免套娃。 */
  embedded?: boolean
}

/** 复制到剪贴板；失败时退化成提示，不静默。 */
async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    message.success('已复制')
  } catch {
    message.warning('浏览器拒绝了剪贴板访问，请手动选中复制')
  }
}

export default function PromptCard({ prompt, embedded = false }: PromptCardProps) {
  const [tab, setTab] = useState('system')

  if (!prompt) {
    const body = (
      <Typography.Text type="secondary">
        本次没有采集提示词（旧后端，或该答案命中缓存、无原始 messages 快照）。
      </Typography.Text>
    )
    return embedded ? body : <Card size="small">{body}</Card>
  }

  const chars = prompt.system.length + prompt.user.length
  const items = [
    {
      key: 'system',
      label: `系统提示词 · ${formatNumber(prompt.system_tokens)} tokens`,
      children: (
        <pre
          className="ekbs-mono"
          style={{
            margin: 0,
            maxHeight: 460,
            overflow: 'auto',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            fontSize: 12,
            lineHeight: 1.6,
          }}
        >
          {prompt.system}
        </pre>
      ),
    },
    {
      key: 'user',
      label: `用户问题 · ${formatNumber(prompt.user_tokens)} tokens`,
      children: (
        <pre
          className="ekbs-mono"
          style={{ margin: 0, whiteSpace: 'pre-wrap', wordBreak: 'break-word', fontSize: 12 }}
        >
          {prompt.user}
        </pre>
      ),
    },
    {
      key: 'raw',
      label: `原样 messages · ${prompt.messages.length} 条`,
      children: (
        <pre
          className="ekbs-mono"
          style={{
            margin: 0,
            maxHeight: 460,
            overflow: 'auto',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            fontSize: 12,
            lineHeight: 1.6,
          }}
        >
          {JSON.stringify(prompt.messages, null, 2)}
        </pre>
      ),
    },
  ]

  const body = (
    <Space direction="vertical" size="small" style={{ width: '100%' }}>
      <Space wrap size={4}>
        <Tag color="blue">{formatNumber(prompt.system_tokens + prompt.user_tokens)} tokens</Tag>
        <Tag>{formatNumber(chars)} 字符</Tag>
        {prompt.history_count > 0 ? <Tag color="gold">含 {prompt.history_count} 条历史</Tag> : null}
        <Tooltip title="复制当前标签页的完整文本">
          <Button
            size="small"
            icon={<CopyOutlined />}
            onClick={() =>
              copyText(
                tab === 'system'
                  ? prompt.system
                  : tab === 'user'
                    ? prompt.user
                    : JSON.stringify(prompt.messages, null, 2),
              )
            }
          >
            复制
          </Button>
        </Tooltip>
      </Space>
      <Alert
        type="info"
        showIcon
        message="这是发给模型的原文"
        description="系统提示词里已内联本次选中的资料块（[1]..[N]），与「模型上下文」卡的编号一一对应。"
      />
      <Tabs activeKey={tab} onChange={setTab} items={items} size="small" />
    </Space>
  )

  return embedded ? body : (
    <Card size="small" title="完整提示词">
      {body}
    </Card>
  )
}
