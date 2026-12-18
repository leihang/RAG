import { describe, expect, it } from 'vitest'
import {
  matchesGhostTask,
  matchesUploadResume,
  type UploadResumeRecord,
  type UploadTaskSnapshot,
} from './uploadResume'

function fileOf(size: number, name: string): File {
  return new File([new Uint8Array(size)], name)
}

describe('matchesUploadResume', () => {
  const base: UploadResumeRecord = {
    upload_id: 'abc',
    rel: '制度/2026/预算.pdf',
    size_bytes: 1024,
    kb_id: 1,
    level: 2,
    visible_dept_ids: ['102'],
    viewer_user_ids: [],
    dest_folder: '制度/2026',
    saved_at: Date.now(),
  }

  it('matches exact rel and size', () => {
    const f = fileOf(1024, '预算.pdf')
    expect(matchesUploadResume(f, '制度/2026/预算.pdf', base)).toBe(true)
  })

  it('rejects size mismatch', () => {
    const f = fileOf(2048, '预算.pdf')
    expect(matchesUploadResume(f, '制度/2026/预算.pdf', base)).toBe(false)
  })

  it('matches by filename tail when dest prefix differs', () => {
    const f = fileOf(1024, '预算.pdf')
    expect(matchesUploadResume(f, '预算.pdf', base)).toBe(true)
  })
})

describe('matchesGhostTask', () => {
  const ghost: UploadTaskSnapshot = {
    key: 'k1',
    rel: '制度/预算.pdf',
    display_name: '制度/预算.pdf',
    size_bytes: 1024,
    status: 'pending',
    percent: 0,
    ghost: true,
  }

  it('rebinds by rel and size', () => {
    const f = fileOf(1024, '预算.pdf')
    expect(matchesGhostTask(ghost, f, '制度/预算.pdf')).toBe(true)
  })

  it('rejects wrong size', () => {
    const f = fileOf(512, '预算.pdf')
    expect(matchesGhostTask(ghost, f, '制度/预算.pdf')).toBe(false)
  })
})
