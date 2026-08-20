import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createProject, fetchProjectSources, fetchProjects } from './projects'

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

describe('MF-1 project API', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('uses the project contract and unwraps its envelope', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse({ ok: true, data: { projects: [{ id: 'p-1', name: '甲', root_relpath: 'projects/p-1', mode: 'book_atom_extraction', language: 'zh-CN', revision: 1, created_at: '2026-08-12T00:00:00Z' }] } }))
      .mockResolvedValueOnce(jsonResponse({ ok: true, data: { project: { id: 'p-2', name: '乙', root_relpath: 'projects/p-2', mode: 'book_atom_extraction', language: 'zh-CN', revision: 1, created_at: '2026-08-12T00:00:00Z' } } }))
      .mockResolvedValueOnce(jsonResponse({ ok: true, data: { works: [{
        id: 'work-1', project_id: 'p / 2', title: '乙', author: '甲', identity_key: 'a'.repeat(64), status: 'active', created_at: '2026-08-12T00:00:00Z',
        documents: [
          { id: 'doc-1', title: '第一卷', source_format: 'txt', canonical_sha256: 'b'.repeat(64) },
          { document_id: 'doc-2', title: '第二卷', source_format: 'epub', canonical_sha256: 'c'.repeat(64) },
        ],
      }] } }))

    expect(await fetchProjects()).toHaveLength(1)
    expect(await createProject('乙')).toMatchObject({ id: 'p-2', name: '乙' })
    await expect(fetchProjectSources('p / 2')).resolves.toMatchObject([
      { id: 'work-1', documents: [{ id: 'doc-1' }, { document_id: 'doc-2' }] },
    ])
    expect(fetchMock).toHaveBeenNthCalledWith(1, '/api/v1/projects', expect.any(Object))
    expect(fetchMock).toHaveBeenNthCalledWith(2, '/api/v1/projects', expect.objectContaining({ method: 'POST' }))
    expect(fetchMock).toHaveBeenNthCalledWith(3, '/api/v1/projects/p%20%2F%202/sources', expect.any(Object))
  })

  it('preserves server message and request id for callers', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({ ok: false, error: { code: 'bad', message: '项目名称不能为空', request_id: 'req-project' } }, 422))
    await expect(createProject('')).rejects.toMatchObject({
      message: '项目名称不能为空', requestId: 'req-project', code: 'bad', status: 422,
    })
  })
})
