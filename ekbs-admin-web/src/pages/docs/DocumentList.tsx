/**
 * 文档管理：左侧知识库/文件夹树 + 面包屑 + 当前目录文件表；列表展示最近变更。
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Breadcrumb, Button, Grid, Input, Select, Space, Table, Tag, Tree, Typography, message } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import type { DataNode } from 'antd/es/tree'
import {
  FolderOutlined,
  FileOutlined,
  HomeOutlined,
} from '@ant-design/icons'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import Auth from '@/components/Auth'
import ClearanceTag from '@/components/ClearanceTag'
import StatusTag from '@/components/StatusTag'
import EmptyState from '@/components/EmptyState'
import PageHeader from '@/components/PageHeader'
import ImpactConfirmModal from './ImpactConfirmModal'
import { formatChangeSummary } from './docChangeHelpers'
import { normalizeBatchResult } from './docUtils'
import {
  batchDocuments,
  browseDocuments,
  listDocuments,
  listKnowledgeBases,
  offlineDocument,
  publishDocument,
  type KnowledgeBaseItem,
} from '@/api/doc'
import type { DocBrowseFolder, DocumentItem } from '@/api/types'
import { personalOwnerText } from '@/utils/personalKb'
import { formatTime } from '@/utils/format'

const BATCH_LIMIT = 500
type BatchAction = 'publish' | 'offline' | 'delete'
const ACTION_TEXT: Record<BatchAction, string> = {
  publish: '批量发布',
  offline: '批量下线',
  delete: '移入回收站',
}

type TableRow =
  | { kind: 'folder'; key: string; name: string; path: string; doc_count: number }
  | ({ kind: 'file'; key: string } & DocumentItem)

function kbTreeKey(kbId: number) {
  return `kb:${kbId}`
}

function folderTreeKey(kbId: number, path: string) {
  return `kb:${kbId}|${path}`
}

export default function DocumentList() {
  const navigate = useNavigate()
  const screens = Grid.useBreakpoint()
  const pinActions = screens.md !== false
  const [searchParams, setSearchParams] = useSearchParams()

  const kbIdParam = Number(searchParams.get('kb_id') || '') || null
  const folderParam = searchParams.get('folder') || ''

  const [kbs, setKbs] = useState<KnowledgeBaseItem[]>([])
  const [kbId, setKbId] = useState<number | null>(kbIdParam)
  const [folder, setFolder] = useState(folderParam)
  const [breadcrumb, setBreadcrumb] = useState<{ name: string; path: string }[]>([])
  const [folders, setFolders] = useState<DocBrowseFolder[]>([])
  const [files, setFiles] = useState<DocumentItem[]>([])
  const [loading, setLoading] = useState(false)
  const [statusFilter, setStatusFilter] = useState<string | undefined>()
  const [levelFilter, setLevelFilter] = useState<number | undefined>()
  const [q, setQ] = useState('')
  const [treeFolderMap, setTreeFolderMap] = useState<Record<string, DocBrowseFolder[]>>({})
  const [selected, setSelected] = useState<DocumentItem[]>([])
  const [pending, setPending] = useState<{
    action: BatchAction
    ids: number[]
    titles: string[]
  } | null>(null)
  const [acting, setActing] = useState(false)

  const syncUrl = useCallback(
    (nextKb: number | null, nextFolder: string) => {
      const params = new URLSearchParams()
      if (nextKb != null) params.set('kb_id', String(nextKb))
      if (nextFolder) params.set('folder', nextFolder)
      setSearchParams(params, { replace: true })
    },
    [setSearchParams],
  )

  useEffect(() => {
    void listKnowledgeBases()
      .then((res) => {
        const items = res.items ?? []
        setKbs(items)
        if (kbId == null && items.length) {
          const first = items[0].kb_id
          setKbId(first)
          syncUrl(first, '')
        }
      })
      .catch((err) => message.error(err instanceof Error ? err.message : String(err)))
    // 仅首屏拉知识库
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const loadBrowse = useCallback(async () => {
    if (kbId == null) {
      setFolders([])
      setFiles([])
      setBreadcrumb([])
      return
    }
    setLoading(true)
    try {
      if (q.trim()) {
        const res = await listDocuments({
          kb_id: kbId,
          folder: folder || undefined,
          status: statusFilter,
          level: levelFilter,
          q: q.trim(),
          limit: 200,
          offset: 0,
        })
        setFolders([])
        setFiles(res.items ?? [])
        const kb = kbs.find((item) => item.kb_id === kbId)
        setBreadcrumb([{ name: kb?.name || `知识库 #${kbId}`, path: '' }])
      } else {
        const res = await browseDocuments({
          kb_id: kbId,
          folder: folder || undefined,
          status: statusFilter,
          level: levelFilter,
        })
        setFolders(res.folders ?? [])
        setFiles(res.files ?? [])
        setBreadcrumb(res.breadcrumb ?? [])
        const mapKey = folderTreeKey(kbId, folder)
        setTreeFolderMap((prev) => ({ ...prev, [mapKey]: res.folders ?? [] }))
        // 也缓存库根
        if (!folder) {
          setTreeFolderMap((prev) => ({
            ...prev,
            [kbTreeKey(kbId)]: res.folders ?? [],
          }))
        }
      }
      setSelected([])
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }, [kbId, folder, statusFilter, levelFilter, q, kbs])

  useEffect(() => {
    void loadBrowse()
  }, [loadBrowse])

  const goTo = (nextKb: number, nextFolder: string) => {
    setKbId(nextKb)
    setFolder(nextFolder)
    setQ('')
    syncUrl(nextKb, nextFolder)
  }

  const treeData: DataNode[] = useMemo(() => {
    const buildFolderNodes = (id: number, parentPath: string, depth: number): DataNode[] => {
      if (depth > 6) return []
      const key = parentPath ? folderTreeKey(id, parentPath) : kbTreeKey(id)
      const kids = treeFolderMap[key] ?? []
      return kids.map((f) => ({
        key: folderTreeKey(id, f.path),
        title: `${f.name}（${f.doc_count}）`,
        icon: <FolderOutlined />,
        isLeaf: false,
        children: buildFolderNodes(id, f.path, depth + 1),
      }))
    }
    return kbs.map((kb) => ({
      key: kbTreeKey(kb.kb_id),
      title: personalOwnerText(kb) || kb.name,
      icon: <HomeOutlined />,
      children: buildFolderNodes(kb.kb_id, '', 0),
    }))
  }, [kbs, treeFolderMap])

  const onLoadTreeData = async (node: DataNode) => {
    const key = String(node.key)
    const matched = /^kb:(\d+)(?:\|(.*))?$/.exec(key)
    if (!matched) return
    const id = Number(matched[1])
    const path = matched[2] || ''
    if (treeFolderMap[key]?.length) return
    try {
      const res = await browseDocuments({ kb_id: id, folder: path || undefined })
      setTreeFolderMap((prev) => ({ ...prev, [key]: res.folders ?? [] }))
    } catch {
      setTreeFolderMap((prev) => ({ ...prev, [key]: [] }))
    }
  }

  const tableRows: TableRow[] = useMemo(() => {
    const folderRows: TableRow[] = folders.map((f) => ({
      kind: 'folder',
      key: `folder:${f.path}`,
      name: f.name,
      path: f.path,
      doc_count: f.doc_count,
    }))
    const fileRows: TableRow[] = files.map((f) => ({
      kind: 'file',
      key: `file:${f.doc_id}`,
      ...f,
    }))
    return [...folderRows, ...fileRows]
  }, [folders, files])

  const runConfirm = async (payload: { reason?: string }) => {
    if (!pending) return
    setActing(true)
    try {
      const res = await batchDocuments(pending.ids, pending.action, payload.reason)
      const outcome = normalizeBatchResult(res)
      const ok = outcome.succeeded
      const failed = outcome.failed
      if (failed.length) {
        message.warning(
          `${ok} 项成功，${failed.length} 项失败：` +
            failed
              .slice(0, 3)
              .map((f) => `#${f.doc_id} ${f.error}`)
              .join('；'),
        )
      } else {
        message.success(
          pending.action === 'delete' ? `${ok} 项已移入回收站` : `${ok} 项已提交`,
        )
      }
      setPending(null)
      setSelected([])
      await loadBrowse()
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err))
    } finally {
      setActing(false)
    }
  }

  const single = async (docId: number, action: 'publish' | 'offline') => {
    try {
      if (action === 'publish') await publishDocument(docId)
      else await offlineDocument(docId)
      message.success(action === 'publish' ? '已发布' : '已下线')
      await loadBrowse()
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err))
    }
  }

  const columns: ColumnsType<TableRow> = [
    {
      title: '名称',
      dataIndex: 'title',
      render: (_v, row) => {
        if (row.kind === 'folder') {
          return (
            <a onClick={() => kbId != null && goTo(kbId, row.path)}>
              <FolderOutlined style={{ marginRight: 8, color: '#1677ff' }} />
              {row.name}
              <Typography.Text type="secondary" style={{ marginLeft: 8 }}>
                {row.doc_count} 篇
              </Typography.Text>
            </a>
          )
        }
        return (
          <Link to={`/docs/${row.doc_id}`}>
            <FileOutlined style={{ marginRight: 8, color: '#64748b' }} />
            {row.title}
          </Link>
        )
      },
    },
    {
      title: '密级',
      width: 90,
      render: (_v, row) => (row.kind === 'file' ? <ClearanceTag level={row.level} /> : '—'),
    },
    {
      title: '状态',
      width: 100,
      render: (_v, row) => (row.kind === 'file' ? <StatusTag status={row.status} /> : '—'),
    },
    {
      title: '分块',
      width: 72,
      render: (_v, row) =>
        row.kind === 'file' ? (
          <Link to={`/chunks/${row.doc_id}`}>{row.chunk_count ?? 0}</Link>
        ) : (
          '—'
        ),
    },
    {
      title: '最近变更',
      width: 180,
      render: (_v, row) =>
        row.kind === 'file' ? formatChangeSummary(row.latest_change) : '—',
    },
    {
      title: '更新时间',
      width: 160,
      render: (_v, row) => (row.kind === 'file' ? formatTime(row.updated_at) : '—'),
    },
    {
      title: '操作',
      width: pinActions ? 240 : 200,
      fixed: pinActions ? 'right' : undefined,
      render: (_v, row) => {
        if (row.kind === 'folder') {
          return (
            <a onClick={() => kbId != null && goTo(kbId, row.path)}>打开</a>
          )
        }
        return (
          <Space size={8} wrap>
            {row.status === 'review' ? (
              <a onClick={() => navigate(`/parse/review/${row.doc_id}`)}>清洗稿</a>
            ) : null}
            <Auth code="doc:document:publish">
              {row.status === 'published' || row.status === 'review' ? null : (
                <a onClick={() => void single(row.doc_id, 'publish')}>发布</a>
              )}
            </Auth>
            <Auth code="doc:document:offline">
              {row.status === 'offline' ? null : (
                <a onClick={() => void single(row.doc_id, 'offline')}>下线</a>
              )}
            </Auth>
            {row.status === 'review' ? null : (
              <a onClick={() => navigate(`/chunks/${row.doc_id}`)}>分块</a>
            )}
            <a onClick={() => navigate(`/docs/${row.doc_id}`)}>详情</a>
            <Auth code="doc:document:delete">
              <a
                style={{ color: '#ff4d4f' }}
                onClick={() =>
                  setPending({
                    action: 'delete',
                    ids: [row.doc_id],
                    titles: [row.title],
                  })
                }
              >
                删除
              </a>
            </Auth>
          </Space>
        )
      },
    },
  ]

  const over = selected.length > BATCH_LIMIT
  const ask = (action: BatchAction) =>
    setPending({
      action,
      ids: selected.map((d) => d.doc_id),
      titles: selected.map((d) => d.title),
    })

  const selectedTreeKey =
    kbId == null ? undefined : folder ? folderTreeKey(kbId, folder) : kbTreeKey(kbId)

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <PageHeader
        eyebrow="KNOWLEDGE ASSETS"
        title="文档管理"
        description="按知识库文件夹浏览文档；查看入库与修改记录。"
        extra={
          <Space>
            <Button onClick={() => navigate('/docs/trash')}>回收站</Button>
            <Auth code="doc:document:create">
              <Button type="primary" onClick={() => navigate('/docs/upload')}>
                上传文档
              </Button>
            </Auth>
          </Space>
        }
      />

      <div className="ekbs-doc-browser">
        <aside className="ekbs-doc-browser-tree">
          <Typography.Text type="secondary" className="ekbs-doc-browser-tree-title">
            知识库
          </Typography.Text>
          <Tree
            showIcon
            treeData={treeData}
            loadData={onLoadTreeData}
            selectedKeys={selectedTreeKey ? [selectedTreeKey] : []}
            onSelect={(keys) => {
              const key = String(keys[0] || '')
              const matched = /^kb:(\d+)(?:\|(.*))?$/.exec(key)
              if (!matched) return
              goTo(Number(matched[1]), matched[2] || '')
            }}
          />
        </aside>

        <section className="ekbs-doc-browser-main">
          <div className="ekbs-doc-browser-toolbar">
            <Breadcrumb
              items={[
                {
                  title: <a onClick={() => kbId != null && goTo(kbId, '')}>全部</a>,
                },
                ...breadcrumb.map((b, idx) => ({
                  title:
                    idx === breadcrumb.length - 1 ? (
                      b.name
                    ) : (
                      <a onClick={() => kbId != null && goTo(kbId, b.path)}>{b.name}</a>
                    ),
                })),
              ]}
            />
            <Space wrap>
              <Select
                allowClear
                placeholder="状态"
                style={{ width: 120 }}
                value={statusFilter}
                onChange={(v) => setStatusFilter(v)}
                options={[
                  { value: 'published', label: '已发布' },
                  { value: 'offline', label: '已下线' },
                ]}
              />
              <Select
                allowClear
                placeholder="密级"
                style={{ width: 100 }}
                value={levelFilter}
                onChange={(v) => setLevelFilter(v)}
                options={[
                  { value: 1, label: 'L1' },
                  { value: 2, label: 'L2' },
                  { value: 3, label: 'L3' },
                  { value: 4, label: 'L4' },
                ]}
              />
              <Input.Search
                allowClear
                placeholder="搜索标题"
                style={{ width: 200 }}
                onSearch={(value) => setQ(value)}
              />
            </Space>
          </div>

          {selected.length > 0 ? (
            <div className="ekbs-doc-browser-alert">
              <Space>
                <span>已选 {selected.length} 项</span>
                {over ? <Tag color="red">超过单次 {BATCH_LIMIT} 条上限</Tag> : null}
                <Auth code="doc:document:publish">
                  <Button size="small" disabled={over} onClick={() => ask('publish')}>
                    批量发布
                  </Button>
                </Auth>
                <Auth code="doc:document:offline">
                  <Button size="small" disabled={over} onClick={() => ask('offline')}>
                    批量下线
                  </Button>
                </Auth>
                <Auth code="doc:document:delete">
                  <Button size="small" danger disabled={over} onClick={() => ask('delete')}>
                    批量删除
                  </Button>
                </Auth>
              </Space>
            </div>
          ) : null}

          <Table<TableRow>
            rowKey="key"
            loading={loading}
            columns={columns}
            dataSource={tableRows}
            scroll={{ x: 960 }}
            pagination={false}
            locale={{
              emptyText: (
                <EmptyState
                  description="当前目录没有文档"
                  actionText="去上传"
                  onAction={() => navigate('/docs/upload')}
                />
              ),
            }}
            rowSelection={{
              selectedRowKeys: selected.map((d) => `file:${d.doc_id}`),
              onChange: (_keys, rows) => {
                setSelected(
                  rows.filter((r): r is Extract<TableRow, { kind: 'file' }> => r.kind === 'file'),
                )
              },
              getCheckboxProps: (row) => ({
                disabled: row.kind === 'folder',
              }),
            }}
          />
        </section>
      </div>

      <ImpactConfirmModal
        open={pending !== null}
        level={
          pending
            ? pending.action === 'delete' || pending.ids.length > 200
              ? 'C'
              : pending.ids.length > 10
                ? 'B'
                : 'A'
            : 'A'
        }
        title={
          pending
            ? pending.action === 'delete' && pending.ids.length === 1
              ? `删除文档「${pending.titles[0]}」`
              : `${ACTION_TEXT[pending.action]}（${pending.ids.length} 篇）`
            : ''
        }
        consequence={
          pending ? (
            <Typography.Text>
              {pending.action === 'delete'
                ? '将移入回收站：立即停止检索并清除索引与解析产物；原件从 raw/ 迁入 trash/，保留 30 天，可在回收站恢复或永久删除。'
                : `确认${ACTION_TEXT[pending.action]}这 ${pending.ids.length} 篇文档？`}
            </Typography.Text>
          ) : null
        }
        impact={
          pending ? (
            <div>
              <div>影响文档：{pending.ids.length} 篇</div>
              <div style={{ maxHeight: 120, overflow: 'auto', marginTop: 4 }}>
                {pending.titles.slice(0, 20).map((t, i) => (
                  <div key={pending.ids[i]}>
                    #{pending.ids[i]} {t}
                  </div>
                ))}
                {pending.titles.length > 20 ? (
                  <div>…等共 {pending.titles.length} 篇</div>
                ) : null}
              </div>
            </div>
          ) : null
        }
        confirmWord={pending?.action === 'delete' ? 'DELETE' : undefined}
        confirmNames={
          pending?.action === 'delete' && pending.ids.length === 1 ? pending.titles : undefined
        }
        requireReason={pending?.action === 'delete'}
        loading={acting}
        onCancel={() => setPending(null)}
        onOk={(p) => void runConfirm(p)}
      />
    </Space>
  )
}
