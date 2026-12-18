import { describe, expect, it } from 'vitest'
import { buildKbTargetTree, findKbTargetLabel, formatKbTarget, parseKbTarget } from './kbTargetTree'

describe('kbTargetTree', () => {
  it('format / parse 往返', () => {
    expect(formatKbTarget(3, '制度/公区')).toBe('kb:3|制度/公区')
    expect(parseKbTarget('kb:3|制度/公区')).toEqual({ kbId: 3, dest: '制度/公区' })
    expect(parseKbTarget('kb:3')).toEqual({ kbId: 3, dest: '' })
  })

  it('findKbTargetLabel 能找到库与文件夹标题', () => {
    const tree = buildKbTargetTree(
      [{ kb_id: 3, code: 'ops', name: '工程部', document_count: 2 }],
      { 3: [{ path: '公区作业', mark: 'L2 · 部门 1 个 · 额外 0 人' }] },
    )
    expect(findKbTargetLabel(tree, 'kb:3')).toBe('工程部（2 篇）')
    expect(findKbTargetLabel(tree, 'kb:3|公区作业')).toContain('公区作业')
    expect(findKbTargetLabel(tree, 'kb:999')).toBeUndefined()
  })
})
