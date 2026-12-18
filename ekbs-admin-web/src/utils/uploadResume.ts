/**
 * 管理台分片上传：刷新页面后恢复 upload_id（服务端 tmp + cache 仍保留约 1 小时）。
 * File 对象无法持久化，用户需重新选择同一文件后继续传剩余分片。
 */

export const UPLOAD_RESUME_STORAGE_KEY = 'ekbs:upload-resume:v1'
export const UPLOAD_FORM_DRAFT_KEY = 'ekbs:upload-form-draft:v1'

export type UploadTaskSnapshot = {
  key: string
  rel?: string
  display_name: string
  size_bytes: number
  status: string
  percent: number
  error?: string
  note?: string
  docId?: number
  /** 切换路由后无 File 对象，需重新选择以对齐 */
  ghost?: boolean
}

export type UploadFormDraft = {
  kb_id?: number | null
  level?: number
  dept_ids?: string[]
  dest_folder?: string
  viewer_user_ids?: number[]
  tasks?: UploadTaskSnapshot[]
  concurrency?: number
  saved_at: number
}

export type UploadResumeRecord = {
  upload_id: string
  rel: string
  size_bytes: number
  kb_id: number | null
  level: number
  visible_dept_ids: string[]
  viewer_user_ids: number[]
  dest_folder: string
  saved_at: number
}

export function loadUploadResume(): UploadResumeRecord | null {
  try {
    const raw = sessionStorage.getItem(UPLOAD_RESUME_STORAGE_KEY)
    if (!raw) return null
    const data = JSON.parse(raw) as UploadResumeRecord
    if (!data?.upload_id || !data.rel || !data.size_bytes) return null
    return data
  } catch {
    return null
  }
}

export function saveUploadResume(record: UploadResumeRecord): void {
  try {
    sessionStorage.setItem(UPLOAD_RESUME_STORAGE_KEY, JSON.stringify(record))
  } catch {
    // 配额满等：不阻断上传
  }
}

export function clearUploadResume(): void {
  try {
    sessionStorage.removeItem(UPLOAD_RESUME_STORAGE_KEY)
  } catch {
    /* ignore */
  }
}

export function loadUploadFormDraft(): UploadFormDraft | null {
  try {
    const raw = sessionStorage.getItem(UPLOAD_FORM_DRAFT_KEY)
    if (!raw) return null
    const data = JSON.parse(raw) as UploadFormDraft
    if (!data || typeof data.saved_at !== 'number') return null
    return data
  } catch {
    return null
  }
}

export function saveUploadFormDraft(draft: UploadFormDraft): void {
  try {
    sessionStorage.setItem(UPLOAD_FORM_DRAFT_KEY, JSON.stringify(draft))
  } catch {
    /* ignore */
  }
}

export function clearUploadFormDraft(): void {
  try {
    sessionStorage.removeItem(UPLOAD_FORM_DRAFT_KEY)
  } catch {
    /* ignore */
  }
}

/** 离开上传页后：用户重新选的文件能否挂回幽灵队列行 */
export function matchesGhostTask(
  ghost: Pick<UploadTaskSnapshot, 'rel' | 'display_name' | 'size_bytes'>,
  file: File,
  rel: string,
): boolean {
  if (ghost.size_bytes !== file.size) return false
  if (ghost.rel && rel === ghost.rel) return true
  const gTail = (ghost.rel ?? ghost.display_name).split('/').pop()
  const relTail = rel.split('/').pop()
  return Boolean(gTail && relTail && gTail === relTail)
}

/** 重新选的文件是否可与中断会话对齐（靠大小 + 相对路径/文件名）。 */
export function matchesUploadResume(file: File, rel: string, record: UploadResumeRecord): boolean {
  if (file.size !== record.size_bytes) return false
  if (rel === record.rel) return true
  const tail = record.rel.split('/').pop()
  const relTail = rel.split('/').pop()
  return Boolean(tail && relTail && tail === relTail)
}
