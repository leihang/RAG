/**
 * 上传页目标知识库选择器。
 * 不用挤在窄 TreeSelect 下拉里：点触发条打开大面板，带搜索 + 可滚动树。
 */
import { useMemo, useState } from 'react'
import { Button, Empty, Input, Modal, Space, Tree, Typography } from 'antd'
import { DownOutlined, FolderOpenOutlined, SearchOutlined } from '@ant-design/icons'
import type { KbTargetNode } from '@/components/kbTargetTree'
import { findKbTargetLabel } from '@/components/kbTargetTree'

type Props = {
  treeData: KbTargetNode[]
  value?: string
  loading?: boolean
  placeholder?: string
  disabled?: boolean
  onChange: (value: string | undefined) => void
  onCreate?: () => void
  onManage?: () => void
}

function filterTree(nodes: KbTargetNode[], keyword: string): KbTargetNode[] {
  const q = keyword.trim().toLowerCase()
  if (!q) return nodes
  const walk = (list: KbTargetNode[]): KbTargetNode[] => {
    const out: KbTargetNode[] = []
    for (const node of list) {
      const selfHit = String(node.title).toLowerCase().includes(q)
      const kids = node.children ? walk(node.children) : []
      if (selfHit || kids.length) {
        const next: KbTargetNode = { ...node }
        if (kids.length) next.children = kids
        else delete next.children
        out.push(next)
      }
    }
    return out
  }
  return walk(nodes)
}

function toAntdTree(nodes: KbTargetNode[]): {
  key: string
  title: string
  selectable?: boolean
  children?: ReturnType<typeof toAntdTree>
}[] {
  return nodes.map((node) => ({
    key: node.value,
    title: node.title,
    selectable: node.selectable !== false,
    ...(node.children?.length ? { children: toAntdTree(node.children) } : {}),
  }))
}

export default function KbTargetPicker({
  treeData,
  value,
  loading,
  placeholder = '选择知识库或文件夹',
  disabled,
  onChange,
  onCreate,
  onManage,
}: Props) {
  const [open, setOpen] = useState(false)
  const [keyword, setKeyword] = useState('')
  const label = findKbTargetLabel(treeData, value) || (value ? String(value) : '')
  const filtered = useMemo(() => filterTree(treeData, keyword), [treeData, keyword])
  const antdTree = useMemo(() => toAntdTree(filtered), [filtered])

  const close = () => {
    setOpen(false)
    setKeyword('')
  }

  return (
    <>
      <Space.Compact style={{ width: '100%' }} className="ekbs-kb-picker-row">
        <button
          type="button"
          className="ekbs-kb-picker-trigger"
          disabled={disabled || loading}
          onClick={() => setOpen(true)}
          aria-haspopup="dialog"
          aria-expanded={open}
        >
          <span className="ekbs-kb-picker-trigger-main">
            <FolderOpenOutlined className="ekbs-kb-picker-trigger-icon" />
            <span className={label ? 'ekbs-kb-picker-trigger-label' : 'ekbs-kb-picker-trigger-placeholder'}>
              {loading ? '正在加载知识库列表…' : label || placeholder}
            </span>
          </span>
          <DownOutlined className="ekbs-kb-picker-trigger-caret" />
        </button>
        {onCreate ? (
          <Button style={{ width: 88 }} onClick={onCreate}>
            新建
          </Button>
        ) : null}
        {onManage ? (
          <Button style={{ width: 72 }} onClick={onManage}>
            管理
          </Button>
        ) : null}
      </Space.Compact>

      <Modal
        title="选择目标知识库"
        open={open}
        onCancel={close}
        footer={
          <Space>
            {value ? (
              <Button
                onClick={() => {
                  onChange(undefined)
                  close()
                }}
              >
                清除选择
              </Button>
            ) : null}
            <Button type="primary" onClick={close}>
              完成
            </Button>
          </Space>
        }
        width={720}
        destroyOnClose
        className="ekbs-kb-picker-modal"
      >
        <Typography.Paragraph type="secondary" style={{ marginBottom: 12 }}>
          点选知识库根，或展开后点文件夹。支持搜索名称。
        </Typography.Paragraph>
        <Input
          allowClear
          prefix={<SearchOutlined />}
          placeholder="搜索知识库 / 文件夹"
          value={keyword}
          onChange={(e) => setKeyword(e.target.value)}
          size="large"
        />
        <div className="ekbs-kb-picker-tree">
          {antdTree.length ? (
            <Tree
              showLine={{ showLeafIcon: false }}
              defaultExpandAll
              selectedKeys={value ? [value] : []}
              treeData={antdTree}
              onSelect={(keys, info) => {
                if (!info.selected || info.node.selectable === false) return
                const key = String(keys[0] ?? '')
                if (!key || key.startsWith('group:')) return
                onChange(key)
                close()
              }}
            />
          ) : (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={keyword ? '没有匹配的知识库或文件夹' : '还没有知识库'}
            />
          )}
        </div>
      </Modal>
    </>
  )
}
