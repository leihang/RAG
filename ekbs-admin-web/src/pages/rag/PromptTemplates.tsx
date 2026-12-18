/**
 * 提示词模板：查看 / 修改 / 恢复默认（落盘 var/prompts/overrides.json）。
 */
import { useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Input,
  Space,
  Tag,
  Typography,
  message,
  Modal,
} from 'antd'
import { listPrompts, resetPrompt, upsertPrompt, type PromptItem } from '@/api/prompts'
import PageHeader from '@/components/PageHeader'
import { useAuth } from '@/hooks/useAuth'

export default function PromptTemplates() {
  const { me } = useAuth()
  const canEdit = Boolean(me?.roles?.includes('super_admin'))
  const [items, setItems] = useState<PromptItem[]>([])
  const [revision, setRevision] = useState('')
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [activeKey, setActiveKey] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)

  const load = async () => {
    setLoading(true)
    setLoadError(null)
    try {
      const body = await listPrompts()
      setItems(body.items ?? [])
      setRevision(body.answer_prompt_revision)
      if (!activeKey && body.items?.[0]) {
        setActiveKey(body.items[0].key)
        setDraft(body.items[0].body)
      } else if (activeKey) {
        const cur = body.items.find((i) => i.key === activeKey)
        if (cur) setDraft(cur.body)
      }
    } catch (err) {
      const text = err instanceof Error ? err.message : String(err)
      setLoadError(text)
      setItems([])
      message.error(text)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const active = useMemo(
    () => items.find((i) => i.key === activeKey) ?? null,
    [items, activeKey],
  )

  const groups = useMemo(() => {
    const map = new Map<string, PromptItem[]>()
    for (const item of items) {
      const list = map.get(item.group) ?? []
      list.push(item)
      map.set(item.group, list)
    }
    return [...map.entries()]
  }, [items])

  const select = (item: PromptItem) => {
    if (active && draft !== active.body) {
      Modal.confirm({
        title: '有未保存修改',
        content: '切换模板会丢弃当前编辑，确认？',
        onOk: () => {
          setActiveKey(item.key)
          setDraft(item.body)
        },
      })
      return
    }
    setActiveKey(item.key)
    setDraft(item.body)
  }

  const save = async () => {
    if (!active) return
    setSaving(true)
    try {
      const resp = await upsertPrompt(active.key, draft)
      setRevision(resp.answer_prompt_revision)
      setItems((prev) => prev.map((i) => (i.key === resp.item.key ? resp.item : i)))
      setDraft(resp.item.body)
      message.success(
        resp.item.bumps_answer_cache
          ? `已保存（答案缓存 revision → ${resp.answer_prompt_revision}）`
          : '已保存',
      )
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err))
    } finally {
      setSaving(false)
    }
  }

  const doReset = async () => {
    if (!active) return
    Modal.confirm({
      title: '恢复默认模板？',
      content: `将清除「${active.title}」的本地覆盖，回到代码内置文案。`,
      onOk: async () => {
        setSaving(true)
        try {
          const resp = await resetPrompt(active.key)
          setRevision(resp.answer_prompt_revision)
          setItems((prev) => prev.map((i) => (i.key === resp.item.key ? resp.item : i)))
          setDraft(resp.item.body)
          message.success('已恢复默认')
        } catch (err) {
          message.error(err instanceof Error ? err.message : String(err))
        } finally {
          setSaving(false)
        }
      },
    })
  }

  const dirty = Boolean(active && draft !== active.body)
  const placeholderTokens = active?.placeholders
    ? active.placeholders.trim().split(/\s+/).filter(Boolean)
    : []

  return (
    <Space direction="vertical" size={20} style={{ width: '100%' }}>
      <PageHeader
        eyebrow="RETRIEVAL & GENERATION"
        title="提示词模板"
        description={(
          <>
            左侧选模板，右侧看用途说明并编辑正文。覆盖写入服务器{' '}
            <Typography.Text code>var/prompts/overrides.json</Typography.Text>
            ，保存后热生效，无需重启。
          </>
        )}
        extra={(
          <Space size={8} wrap>
            <Tag>答案缓存 revision · {revision || '—'}</Tag>
            {!canEdit ? <Tag color="blue">只读（仅超管可改）</Tag> : <Tag color="green">可编辑</Tag>}
            <Button loading={loading} onClick={() => void load()} disabled={saving}>
              刷新列表
            </Button>
          </Space>
        )}
      />
      {loadError ? (
        <Alert
          type="error"
          showIcon
          message="加载失败"
          description={loadError}
          action={
            <Button size="small" onClick={() => void load()}>
              重试
            </Button>
          }
        />
      ) : null}

      <div
        className="ekbs-prompt-layout"
        style={{
          display: 'grid',
          gridTemplateColumns: 'minmax(260px, 320px) minmax(0, 1fr)',
          gap: 16,
          alignItems: 'start',
        }}
      >
        <Card
          size="small"
          title={`模板目录（${items.length}）`}
          styles={{
            body: {
              padding: '4px 0 8px',
              maxHeight: 'calc(100vh - 220px)',
              overflow: 'auto',
            },
          }}
        >
          {!loading && !loadError && items.length === 0 ? (
            <Typography.Text type="secondary" style={{ padding: '0 16px' }}>
              暂无模板
            </Typography.Text>
          ) : null}
          {groups.map(([group, list]) => (
            <div key={group} style={{ marginBottom: 4 }}>
              <div
                style={{
                  padding: '10px 16px 6px',
                  fontSize: 12,
                  fontWeight: 600,
                  color: 'rgba(0,0,0,0.45)',
                  letterSpacing: 0.4,
                }}
              >
                {group}
              </div>
              {list.map((item) => {
                const selected = item.key === activeKey
                return (
                  <button
                    key={item.key}
                    type="button"
                    aria-pressed={selected}
                    onClick={() => select(item)}
                    style={{
                      display: 'block',
                      width: '100%',
                      textAlign: 'left',
                      border: 'none',
                      borderLeft: selected ? '3px solid var(--ekbs-primary)' : '3px solid transparent',
                      background: selected ? 'rgba(47,91,234,0.08)' : 'transparent',
                      padding: '10px 14px 10px 13px',
                      cursor: 'pointer',
                    }}
                  >
                    <div
                      style={{
                        fontSize: 13,
                        fontWeight: selected ? 600 : 500,
                        color: 'rgba(0,0,0,0.88)',
                        lineHeight: 1.4,
                        marginBottom: 4,
                      }}
                    >
                      {item.title}
                    </div>
                    <div
                      style={{
                        fontSize: 12,
                        color: 'rgba(0,0,0,0.45)',
                        lineHeight: 1.45,
                        marginBottom: 6,
                        display: '-webkit-box',
                        WebkitLineClamp: 2,
                        WebkitBoxOrient: 'vertical',
                        overflow: 'hidden',
                      }}
                    >
                      {item.description}
                    </div>
                    <Space size={4} wrap>
                      {item.overridden ? <Tag color="orange">已覆盖</Tag> : <Tag>默认</Tag>}
                      {item.bumps_answer_cache ? <Tag color="purple">抬缓存</Tag> : null}
                    </Space>
                  </button>
                )
              })}
            </div>
          ))}
        </Card>

        <Card
          size="small"
          title={
            active ? (
              <Space size={8} wrap>
                <span>{active.title}</span>
                {active.overridden ? <Tag color="orange">已覆盖</Tag> : <Tag>默认</Tag>}
                {dirty ? <Tag color="gold">未保存</Tag> : null}
              </Space>
            ) : (
              '选择左侧模板'
            )
          }
          extra={
            active ? (
              <Space>
                <Button onClick={() => void doReset()} disabled={!canEdit || saving || !active.overridden}>
                  恢复默认
                </Button>
                <Button
                  type="primary"
                  onClick={() => void save()}
                  disabled={!canEdit || saving || !dirty}
                  loading={saving}
                >
                  保存
                </Button>
              </Space>
            ) : null
          }
          styles={{
            body: {
              maxHeight: 'calc(100vh - 220px)',
              overflow: 'auto',
              padding: 16,
            },
          }}
        >
          {active ? (
            <Space direction="vertical" size={16} style={{ width: '100%' }}>
              <div
                style={{
                  background: '#f7f8fa',
                  border: '1px solid #f0f0f0',
                  borderRadius: 8,
                  padding: '12px 14px',
                }}
              >
                <Typography.Text strong style={{ display: 'block', marginBottom: 8 }}>
                  用途说明
                </Typography.Text>
                <Typography.Paragraph
                  style={{
                    marginBottom: 0,
                    whiteSpace: 'pre-wrap',
                    lineHeight: 1.7,
                    color: 'rgba(0,0,0,0.75)',
                  }}
                >
                  {active.usage || active.description}
                </Typography.Paragraph>
              </div>

              <Descriptions
                size="small"
                bordered
                column={1}
                labelStyle={{ width: 112, background: '#fafafa' }}
              >
                <Descriptions.Item label="模板 key">
                  <Typography.Text className="ekbs-mono" copyable>
                    {active.key}
                  </Typography.Text>
                </Descriptions.Item>
                <Descriptions.Item label="所属分组">{active.group}</Descriptions.Item>
                <Descriptions.Item label="占位符">
                  {placeholderTokens.length ? (
                    <Space size={6} wrap>
                      {placeholderTokens.map((token) => (
                        <Typography.Text key={token} code className="ekbs-mono">
                          {token}
                        </Typography.Text>
                      ))}
                    </Space>
                  ) : (
                    <Typography.Text type="secondary">无（固定文案）</Typography.Text>
                  )}
                </Descriptions.Item>
                <Descriptions.Item label="改动影响">
                  {active.bumps_answer_cache
                    ? '保存后抬升答案缓存 revision，旧答案缓存失效'
                    : '热更新提示词；存量已入库数据通常需重跑相关流程才完全吃到新口径'}
                </Descriptions.Item>
              </Descriptions>

              <div>
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'baseline',
                    marginBottom: 8,
                  }}
                >
                  <Typography.Text strong>提示词正文</Typography.Text>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    {draft.length.toLocaleString()} 字
                    {dirty ? ' · 与已保存版本不同' : ''}
                  </Typography.Text>
                </div>
                <Input.TextArea
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  autoSize={{ minRows: 18, maxRows: 42 }}
                  disabled={!canEdit}
                  className="ekbs-mono"
                  style={{
                    fontSize: 13,
                    lineHeight: 1.65,
                    fontFamily:
                      'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace',
                  }}
                />
              </div>

              {dirty ? (
                <Alert type="warning" showIcon message="有未保存修改，切换左侧模板会丢弃当前编辑" />
              ) : null}
              {!canEdit ? (
                <Alert type="info" showIcon message="当前账号只读：仅超级管理员可以保存或恢复默认" />
              ) : null}
            </Space>
          ) : (
            <Typography.Text type="secondary">请从左侧选择一条模板</Typography.Text>
          )}
        </Card>
      </div>
    </Space>
  )
}
