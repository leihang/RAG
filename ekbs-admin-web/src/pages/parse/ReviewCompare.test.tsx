import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getDocument: vi.fn(),
  getParseDraft: vi.fn(),
  fetchParseDraftFigure: vi.fn(),
  saveParseDraft: vi.fn(),
  approveParseTask: vi.fn(),
  rejectParseTask: vi.fn(),
}))

vi.mock('@/api/doc', () => ({
  getDocument: api.getDocument,
}))

vi.mock('@/api/parse', () => ({
  getParseDraft: api.getParseDraft,
  fetchParseDraftFigure: api.fetchParseDraftFigure,
  saveParseDraft: api.saveParseDraft,
  approveParseTask: api.approveParseTask,
  rejectParseTask: api.rejectParseTask,
}))

vi.mock('@/components/Auth', () => ({
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}))

import ReviewCompare from './ReviewCompare'

beforeEach(() => {
  api.getDocument.mockReset()
  api.getParseDraft.mockReset()
  api.getDocument.mockResolvedValue({
    doc_id: 76,
    title: '空调保养合同',
    source_path: '/data/raw/pdf-扫描/空调保养合同.pdf',
    status: 'review',
  })
  api.getParseDraft.mockResolvedValue({
    task_id: 76,
    status: 'review',
    markdown: '# 清洗后正文\n[表格 1]\n',
    engine: 'mineru',
    tables: [
      {
        table_id: '1',
        page: 1,
        body_html: '<table><tr><td>序号</td><td>项目</td></tr></table>',
        chars: 40,
      },
    ],
    figures: [
      {
        figure_id: 'abc123',
        page: 7,
        caption: '',
        ocr_text: '',
        has_image: true,
        kind: 'faint',
        display_hint: '淡色附图，预览已自动增强对比',
      },
    ],
  })
  api.fetchParseDraftFigure.mockResolvedValue(
    new Blob([new Uint8Array([0xff, 0xd8, 0xff])], { type: 'image/jpeg' }),
  )
  Object.defineProperty(URL, 'createObjectURL', {
    writable: true,
    value: vi.fn(() => 'blob:mock-fig'),
  })
  Object.defineProperty(URL, 'revokeObjectURL', {
    writable: true,
    value: vi.fn(),
  })
})

describe('清洗稿复核', () => {
  it('拉取清洗稿并渲染单栏复核页', async () => {
    render(
      <MemoryRouter initialEntries={['/parse/review/76']}>
        <Routes>
          <Route path="/parse/review/:docId" element={<ReviewCompare />} />
        </Routes>
      </MemoryRouter>,
    )

    await waitFor(() => expect(api.getParseDraft).toHaveBeenCalledWith(76))
    expect(api.getDocument).toHaveBeenCalledWith(76)
    expect(await screen.findByText(/清洗稿复核 —/)).toBeInTheDocument()
    expect(screen.queryByText('原件')).toBeNull()
    expect(screen.getByText('清洗稿（正文）')).toBeInTheDocument()
    expect(screen.getByText(/表格（1）/)).toBeInTheDocument()
    expect(screen.getByText(/图片（1）/)).toBeInTheDocument()
    expect(screen.getByText('[图片 abc123]')).toBeInTheDocument()
    expect(screen.getByText(/\[表格 1\]/)).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: /删\s*除/ })).toHaveLength(2)
    expect(screen.getAllByRole('button', { name: /修\s*改/ })).toHaveLength(2)
    expect(screen.getByTitle('清洗稿正文')).toBeInTheDocument()
    expect(document.querySelector('textarea')).toBeNull()
  })

  it('非 review 状态只读提示，不展示确认按钮', async () => {
    api.getDocument.mockResolvedValue({
      doc_id: 113,
      title: '设备编号作业指导书',
      source_path: '/data/raw/doc文档/DOC-GC-02设备编号作业指导书.docx',
      status: 'published',
    })
    api.getParseDraft.mockResolvedValue({
      task_id: 113,
      status: 'published',
      markdown: '1. 目的\n',
      engine: 'docx',
      tables: [],
      figures: [],
    })

    render(
      <MemoryRouter initialEntries={['/parse/review/113']}>
        <Routes>
          <Route path="/parse/review/:docId" element={<ReviewCompare />} />
          <Route path="/chunks/:docId" element={<div>分块页</div>} />
        </Routes>
      </MemoryRouter>,
    )

    // published 会 redirect 到分块页
    expect(await screen.findByText('分块页')).toBeInTheDocument()
  })
})
