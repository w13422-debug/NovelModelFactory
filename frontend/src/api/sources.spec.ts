import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  commitSourceImport,
  createSourcePreflight,
  decideSourceIssue,
  discardSourceImport,
  fetchSourceImportTree,
  fetchSourceParagraph,
  fetchSourceTree,
  updateSourceNode,
} from './sources'

function response(data: unknown) {
  return new Response(JSON.stringify({ ok: true, data }), {
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('MF-1 source API', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('maps the source workflow onto the v1 paths', async () => {
    type NodeUpdate = Parameters<typeof updateSourceNode>[3]
    const kindIsReviewField: 'kind' extends keyof NodeUpdate ? true : false = false
    expect(kindIsReviewField).toBe(false)

    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response({ import: { id: 'import-1', project_id: 'p1', request_key: 'key', state: 'preflight' } }))
      .mockResolvedValueOnce(response({ tree: { nodes: [] } }))
      .mockResolvedValueOnce(response({ import: { id: 'import-1', project_id: 'p1', request_key: 'key', state: 'preflight' } }))
      .mockResolvedValueOnce(response({ import: { id: 'import-1', project_id: 'p1', request_key: 'key', state: 'preflight' } }))
      .mockResolvedValueOnce(response({ import: { id: 'import-1', project_id: 'p1', request_key: 'key', state: 'committed' } }))
      .mockResolvedValueOnce(response({ import: { id: 'import-1', project_id: 'p1', request_key: 'key', state: 'discarded' } }))
      .mockResolvedValueOnce(response({ document: {}, nodes: [] }))
      .mockResolvedValueOnce(response({ paragraph: { id: 'p-1', document_id: 'doc-1', node_id: 'node-1', ordinal: 1, text: '证据', char_start: 0, char_end: 2, locator: {} } }))

    await createSourcePreflight('p 1', {
      path: 'C:\\甲.txt', title: '甲', author: '', source_format: 'txt', request_key: 'key',
    })
    await fetchSourceImportTree('import / 1')
    await updateSourceNode('import-1', 'node-1', 3, { title: '第1章', confidence: 'confirmed' })
    await decideSourceIssue('import-1', 'issue-1', 4, 'accepted')
    await commitSourceImport('import-1', 5)
    await discardSourceImport('import-1', 6)
    await fetchSourceTree('doc-1')
    await fetchSourceParagraph('paragraph-1')

    expect(fetchMock.mock.calls.map(([path, init]) => [
      path, (init as RequestInit | undefined)?.method ?? 'GET',
    ])).toEqual([
      ['/api/v1/projects/p%201/sources/preflight', 'POST'],
      ['/api/v1/source-imports/import%20%2F%201/tree', 'GET'],
      ['/api/v1/source-imports/import-1/nodes/node-1', 'PATCH'],
      ['/api/v1/source-imports/import-1/issues/issue-1/decision', 'POST'],
      ['/api/v1/source-imports/import-1/commit', 'POST'],
      ['/api/v1/source-imports/import-1/discard', 'POST'],
      ['/api/v1/sources/doc-1/tree', 'GET'],
      ['/api/v1/source-paragraphs/paragraph-1', 'GET'],
    ])
    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string)).toMatchObject({
      request_key: 'key',
    })
    expect(JSON.parse((fetchMock.mock.calls[2][1] as RequestInit).body as string)).toEqual({
      expected_revision: 3,
      title: '第1章',
      confidence: 'confirmed',
    })
    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string)).toMatchObject({
      source_format: 'txt',
    })
    expect(JSON.parse((fetchMock.mock.calls[3][1] as RequestInit).body as string)).toEqual({
      expected_revision: 4,
      decision: 'accepted',
    })
  })
})
