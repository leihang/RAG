/**
 * 路由表（方案 05 §2.3 路由表的**首期子集**：自研 6 模块）。
 *
 * 二期模块（知识库管理、模型/Prompt 配置、评估标注、数据源接入、系统设置…）
 * 与其"预留权限点"对应的入口**首期不渲染** —— 方案 §3.4 约束 2 的硬要求。
 */
import { lazy, type ComponentType, type LazyExoticComponent } from 'react'

export interface AppRoute {
  path: string
  Component: LazyExoticComponent<ComponentType>
  /** 页面要求的权限点 */
  perm?: string
}

const Dashboard = lazy(() => import('@/pages/dashboard'))
const DocList = lazy(() => import('@/pages/docs/DocumentList'))
const DocTrash = lazy(() => import('@/pages/docs/DocumentTrash'))
const DocUpload = lazy(() => import('@/pages/docs/DocumentUpload'))
const DocImport = lazy(() => import('@/pages/import/ImportDirs'))
const DocDetail = lazy(() => import('@/pages/docs/DocumentDetail'))
const DocRecommendList = lazy(() => import('@/pages/docs/DocRecommendList'))
const ParseTasks = lazy(() => import('@/pages/parse/ParseTaskList'))
const ReviewCompare = lazy(() => import('@/pages/parse/ReviewCompare'))
const ChunkDocList = lazy(() => import('@/pages/chunks/ChunkDocList'))
const ChunkExplorer = lazy(() => import('@/pages/chunks/ChunkExplorer'))
const Playground = lazy(() => import('@/pages/rag/Playground'))
const PromptTemplates = lazy(() => import('@/pages/rag/PromptTemplates'))
const UserList = lazy(() => import('@/pages/iam/UserList'))
const RoleList = lazy(() => import('@/pages/iam/RoleList'))
const DeptMapping = lazy(() => import('@/pages/iam/DeptMapping'))
const AclConsole = lazy(() => import('@/pages/iam/AclConsole'))
const PermChangeList = lazy(() => import('@/pages/iam/PermChangeList'))
const QaSessionList = lazy(() => import('@/pages/logs/QaSessionList'))
const AuditEvents = lazy(() => import('@/pages/logs/AuditEvents'))
const DocAccessList = lazy(() => import('@/pages/logs/DocAccessList'))

export const ROUTES: AppRoute[] = [
  { path: 'dashboard', Component: Dashboard, perm: 'sys:dashboard:read' },
  { path: 'docs/list', Component: DocList, perm: 'doc:document:read' },
  { path: 'docs/trash', Component: DocTrash, perm: 'doc:document:read' },
  { path: 'docs/upload', Component: DocUpload, perm: 'doc:document:create' },
  // 服务器目录导入：与 upload 同权限点，也必须排在 :docId 之前
  { path: 'docs/import', Component: DocImport, perm: 'doc:document:create' },
  // 代表问句工作台：固定路径须在 :docId 之前
  { path: 'docs/recommends', Component: DocRecommendList, perm: 'doc:document:read' },
  // 具体 :docId 必须放在 trash/upload/list/recommends 之后，避免把固定路径当成 id
  { path: 'docs/:docId', Component: DocDetail, perm: 'doc:document:read' },
  { path: 'parse/tasks', Component: ParseTasks, perm: 'parse:task:read' },
  { path: 'parse/review/:docId', Component: ReviewCompare, perm: 'parse:task:read' },
  // chunks 列表必须排在 :docId 之前
  { path: 'chunks', Component: ChunkDocList, perm: 'doc:chunk:read' },
  { path: 'chunks/:docId', Component: ChunkExplorer, perm: 'doc:chunk:read' },
  { path: 'rag/playground', Component: Playground, perm: 'rag:playground:run' },
  { path: 'rag/prompts', Component: PromptTemplates, perm: 'rag:playground:run' },
  { path: 'iam/accounts', Component: UserList, perm: 'perm:user:read' },
  { path: 'iam/roles', Component: RoleList, perm: 'perm:role:read' },
  { path: 'iam/depts', Component: DeptMapping, perm: 'perm:dept:read' },
  { path: 'iam/acl', Component: AclConsole, perm: 'perm:acl:read' },
  { path: 'iam/perm-changes', Component: PermChangeList, perm: 'perm:audit:read' },
  // 可选 sessionId：点右侧用户只改参数，列表组件不卸载，不会切进另一页
  { path: 'logs/qa/:sessionId?', Component: QaSessionList, perm: 'audit:qa:read' },
  { path: 'logs/audit', Component: AuditEvents, perm: 'audit:qa:read_all' },
  { path: 'logs/doc-access', Component: DocAccessList, perm: 'audit:trace:read' },
]
