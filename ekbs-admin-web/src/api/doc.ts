import { http } from './client'
import type {
  DocBrowseResult,
  DocumentChangeItem,
  DocumentItem,
  Page,
} from './types'

export interface DocListQuery {
  limit?: number
  offset?: number
  kb_id?: number
  status?: string
  include_chunked?: boolean
  level?: number
  q?: string
  /** 相对知识库根的文件夹前缀；需配合 kb_id */
  folder?: string
}

export const listDocuments = (params: DocListQuery = {}) =>
  http.get('/docs/documents', { params }) as Promise<Page<DocumentItem>>

export interface DocBrowseQuery {
  kb_id: number
  folder?: string
  status?: string
  include_chunked?: boolean
  level?: number
  q?: string
}

export const browseDocuments = (params: DocBrowseQuery) =>
  http.get('/docs/browse', { params }) as Promise<DocBrowseResult>

export const listDocumentChanges = (
  docId: number,
  params: { limit?: number; offset?: number } = {},
) =>
  http.get(`/docs/documents/${docId}/changes`, { params }) as Promise<
    Page<DocumentChangeItem>
  >

/** 详情是**嵌套**的：`{document, chunks:{child,parent}, shards, citation_count}`。
 *  注意 `document` 里**没有** `chunk_count`（那是列表接口才有的字段），
 *  分块数要从 `chunks` 求和 —— 早先把详情当扁平对象读，页面直接白屏。 */
export interface DocumentDetail {
  document: DocumentItem
  chunks?: { child?: number; parent?: number; table?: number; figure?: number }
  shards?: string[]
  citation_count?: number
}

export const getDocumentDetail = (docId: number) =>
  http.get(`/docs/documents/${docId}`) as Promise<DocumentDetail>

/** 只要文档本体时的便捷封装。 */
export const getDocument = async (docId: number): Promise<DocumentItem> =>
  (await getDocumentDetail(docId)).document

export const updateDocument = (docId: number, body: Record<string, unknown>) =>
  http.put(`/docs/documents/${docId}`, body) as Promise<unknown>

export const publishDocument = (docId: number, reason?: string) =>
  http.post(`/docs/documents/${docId}/publish`, { reason }) as Promise<unknown>

export const unpublishDocument = (docId: number, reason?: string) =>
  http.post(`/docs/documents/${docId}/unpublish`, { reason }) as Promise<unknown>

export const offlineDocument = (docId: number, reason?: string) =>
  http.post(`/docs/documents/${docId}/offline`, { reason }) as Promise<unknown>

/** 默认软删进回收站（原件保留 30 天）；`hard: true` 才物理删行并清 raw。 */
export const deleteDocument = (
  docId: number,
  opts: { hard?: boolean; purge_assets?: boolean; reason?: string } = {},
) =>
  http.delete(`/docs/documents/${docId}`, {
    params: {
      hard: opts.hard ?? false,
      purge_assets: opts.purge_assets ?? true,
      reason: opts.reason ?? '',
    },
  }) as Promise<unknown>

export const restoreDocument = (docId: number, reason?: string) =>
  http.post(`/docs/documents/${docId}/restore`, {}, {
    params: { reason: reason ?? '' },
  }) as Promise<{ doc_id: number; status: string; hint?: string }>

/** 批量动作（后端按动作分别鉴权）。 */
/**
 * 批量发布/下线/改密级/删除。
 *
 * ⚠️ 返回类型按**后端真实报文**写（`ekbs/api/docs.py::batch_documents`）：
 * `{action, succeeded: <数字>, results: [{doc_id, ok, status|error}]}`。
 * 原先这里声明成 `{succeeded?: number[]; failed?: [...]}` —— 两个字段后端都不发，
 * 于是调用方 `res.succeeded.length` 恒为 undefined、`res.failed` 恒为空数组，
 * **部分失败会被显示成"全部已提交"**。消费方请一律过 `normalizeBatchResult`。
 */
export interface BatchRawResult {
  action: string
  succeeded: number
  results: { doc_id: number; ok: boolean; status?: string; error?: string }[]
}

export const batchDocuments = (
  docIds: number[],
  action: string,
  reason?: string,
  opts: { hard?: boolean; purge_assets?: boolean } = {},
) =>
  http.post('/docs/documents/batch', {
    doc_ids: docIds,
    action,
    reason,
    hard: opts.hard ?? false,
    purge_assets: opts.purge_assets ?? true,
  }) as Promise<BatchRawResult>

/** 上传三段式（方案 §4.4 / §6.5）。 */
export interface UploadInitBody {
  /** 相对路径（上传文件夹时是 `制度/2026/预算表.xlsx`），后端会保留层级 */
  filename: string
  /** 可选标题；不传则后端用文件名的最后一段 */
  title?: string | null
  size_bytes: number
  checksum?: string | null
  kb_id?: number | null
  kb_code?: string | null
  level?: number
  visible_dept_ids?: string[]
  /** 额外可查看的人，用户编号，可多选 */
  viewer_user_ids?: number[]
}

export type UploadInitResp =
  | { instant: true; doc_id: number; message?: string }
  | { instant: false; upload_id: string; chunk_size_hint: number; uploaded_chunks?: number[] }

/** 全局 http 默认 60s；单片 8MB + complete 合并大文件在弱网/远程 API 上容易踩线。 */
const UPLOAD_HTTP_TIMEOUT_MS = 15 * 60_000

/** 按分片大小给下限：假设 100KB/s 仍能传完一片（再与全局上传上限取大）。 */
function chunkUploadTimeoutMs(blob: Blob): number {
  const floor = Math.ceil(blob.size / (100 * 1024)) * 1000
  return Math.max(UPLOAD_HTTP_TIMEOUT_MS, floor + 30_000)
}

export const uploadCheckHash = (checksum: string, filename?: string, sizeBytes?: number) =>
  http.post(
    '/docs/upload/check-hash',
    {
      checksum,
      filename: filename ?? null,
      size_bytes: sizeBytes ?? null,
    },
    { timeout: UPLOAD_HTTP_TIMEOUT_MS },
  ) as Promise<{ instant: boolean; doc_id?: number; message?: string }>

export const uploadStatus = (uploadId: string) =>
  http.get(`/docs/upload/${uploadId}/status`, {
    timeout: UPLOAD_HTTP_TIMEOUT_MS,
  }) as Promise<{
    upload_id: string
    uploaded_chunks: number[]
    chunk_size_hint: number
    size_bytes: number
  }>

export const uploadInit = (body: UploadInitBody) =>
  http.post('/docs/upload/init', body, { timeout: UPLOAD_HTTP_TIMEOUT_MS }) as Promise<UploadInitResp>

export const uploadChunk = (uploadId: string, index: number, blob: Blob, filename: string) => {
  const form = new FormData()
  // 方案 §6.5 字段名 + 现有别名一并提交，后端两者都认
  form.append('chunk', blob, filename)
  form.append('file', blob, filename)
  form.append('chunk_index', String(index))
  form.append('index', String(index))
  return http.post(`/docs/upload/${uploadId}/chunk`, form, {
    timeout: chunkUploadTimeoutMs(blob),
  }) as Promise<{
    upload_id: string
    received: number
    index: number
    uploaded_chunks?: number[]
  }>
}

export const uploadComplete = (uploadId: string) =>
  http.post(`/docs/upload/${uploadId}/complete`, undefined, {
    timeout: UPLOAD_HTTP_TIMEOUT_MS,
  }) as Promise<{
    doc_id: number
    status: string
    checksum: string
    path: string
  }>


// ---------------------------------------------------------------------------
// 知识库管理（方案 05 §8.1 的 /kb/knowledge-bases；本轮补齐）
// ---------------------------------------------------------------------------

export interface KnowledgeBaseItem {
  kb_id: number
  code: string
  name: string
  description?: string | null
  default_level: number
  status?: number
  document_count?: number
  owner_user_id?: number | null
  owner_nick?: string | null
  owner_dingtalk_userid?: string | null
}

export const listKnowledgeBases = () =>
  http.get('/kb/knowledge-bases') as Promise<{ items: KnowledgeBaseItem[]; total: number }>

export const createKnowledgeBase = (body: {
  code: string
  name: string
  description?: string
  default_level?: number
}) => http.post('/kb/knowledge-bases', body) as Promise<KnowledgeBaseItem>

export const updateKnowledgeBase = (kbId: number, body: { name?: string; description?: string; default_level?: number }) =>
  http.put(`/kb/knowledge-bases/${kbId}`, body) as Promise<KnowledgeBaseItem>

export const deleteKnowledgeBase = (kbId: number) =>
  http.delete(`/kb/knowledge-bases/${kbId}`) as Promise<{ kb_id: number; deleted: boolean }>

/** 代表问句（推荐问答工作台）；列表一行一文档，问句在 items */
export interface DocRecommendItem {
  doc_id: number
  recommend_id?: number | null
  title: string
  doc_status?: string | null
  kb_id?: number | null
  kb_code?: string | null
  kb_name?: string | null
  question?: string | null
  question_count?: number
  status?: string | null
  rerank_score?: number | null
  updated_at?: string | null
  items?: DocRecommendRow[]
}

export interface DocRecommendRow {
  recommend_id: number
  doc_id: number
  question: string
  status: string | null
  rerank_score: number | null
  updated_at?: string | null
}

export interface DocRecommendQuery {
  status?: string
  doc_status?: string
  q?: string
  missing?: boolean
  limit?: number
  offset?: number
}

export const listDocRecommends = (params: DocRecommendQuery = {}) =>
  http.get('/docs/recommends', { params }) as Promise<Page<DocRecommendItem>>

export const getDocRecommend = (docId: number) =>
  http.get(`/docs/documents/${docId}/recommend`) as Promise<{
    doc_id: number
    question: string | null
    status: string | null
    rerank_score: number | null
    recommend_id?: number | null
    updated_at?: string | null
    doc_status?: string | null
    items?: DocRecommendRow[]
  }>

export interface DocRecommendVerifyCitation {
  doc_id?: number | null
  title?: string | null
  rerank_score?: number | null
  page?: number | null
}

export interface DocRecommendSaveResult {
  doc_id: number
  recommend_id: number
  question: string
  status: string
  rerank_score: number | null
  verified: boolean | null
  refusal_reason?: string | null
  /** 证据门禁抖动：已绑定本篇但需人工核对答案后再确认 */
  needs_manual_confirm?: boolean | null
  /** 验证时返回：与问答同路径的答案快照 */
  answer?: string | null
  refused?: boolean | null
  top_score?: number | null
  citations?: DocRecommendVerifyCitation[]
  /** 引用/上下文是否命中本篇文档 */
  bound_to_doc?: boolean | null
}

export const saveDocRecommend = (
  docId: number,
  body: {
    question: string
    verify?: boolean
    confirm?: boolean
    recommend_id?: number | null
  },
) =>
  http.put(`/docs/documents/${docId}/recommend`, body, {
    // 保存并验证会跑完整问答，可能超过默认 60s
    timeout: body.verify ? 180_000 : 60_000,
  }) as Promise<DocRecommendSaveResult>

export const deleteDocRecommend = (docId: number, recommendId: number) =>
  http.delete(`/docs/documents/${docId}/recommend/${recommendId}`) as Promise<{
    doc_id: number
    recommend_id: number
    deleted: boolean
  }>

export const verifyDocRecommendByDoc = (docId: number, recommendId?: number) =>
  http.post(`/docs/documents/${docId}/recommend/verify`, null, {
    params: recommendId != null ? { recommend_id: recommendId } : undefined,
    // 真实问答验证（检索+生成+门禁）常超过默认 60s
    timeout: 180_000,
  }) as Promise<DocRecommendSaveResult>

export const generateDocRecommendByDoc = (
  docId: number,
  body: { question?: string; count?: number } = {},
) =>
  http.post(`/docs/documents/${docId}/recommend/generate`, body, {
    timeout: 120_000,
  }) as Promise<{
    doc_id: number
    recommend_id: number
    question: string
    status: string
    count?: number
    items?: DocRecommendRow[]
  }>
