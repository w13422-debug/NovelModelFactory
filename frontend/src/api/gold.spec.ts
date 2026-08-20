import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  Mf0ApiError,
  approveGoldRecord,
  deleteGoldChunk,
  fetchGoldOverview,
  freezeGoldGeneration,
  restoreGoldChunk,
  saveGoldRecord,
} from './gold'

afterEach(() => vi.unstubAllGlobals())

function response(data: unknown, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: () => Promise.resolve(JSON.stringify(data)),
  }
}

describe('MF-0 Gold API', () => {
  it('URL-encodes generation ids and reads progress', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        ok: true,
        data: {
          schema: 'model-factory-mf0-selection-gold-overview/v1',
          progress: { total: 200, approved: 0, draft: 0, unstarted: 200 },
          chunks: [],
        },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)
    await expect(fetchGoldOverview('generation with space')).resolves.toMatchObject({
      progress: { total: 200 },
    })
    expect(fetchMock.mock.calls[0][0]).toContain('generation%20with%20space')
  })

  it('sends the full target and integer CAS revision', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ ok: true, data: { current_record: {} } }))
    vi.stubGlobal('fetch', fetchMock)
    await saveGoldRecord('generation', 'chunk', 3, [])
    const request = fetchMock.mock.calls[0][1] as RequestInit
    expect(JSON.parse(String(request.body))).toEqual({ expected_current_revision: 3, items: [] })
  })

  it('uses a dedicated confirmation for an empty Gold record', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ ok: true, data: { current_record: {} } }))
    vi.stubGlobal('fetch', fetchMock)
    await approveGoldRecord('generation', 'record', 'local-author', true)
    const request = fetchMock.mock.calls[0][1] as RequestInit
    expect(JSON.parse(String(request.body))).toMatchObject({
      confirmation: 'approve-human-local-empty-gold-record',
      local_reviewer_ref: 'local-author',
    })
  })

  it('sends an explicit freeze confirmation', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ ok: true, data: { status: 'pass' } }))
    vi.stubGlobal('fetch', fetchMock)
    await freezeGoldGeneration('generation', 'local-author')
    const request = fetchMock.mock.calls[0][1] as RequestInit
    expect(JSON.parse(String(request.body))).toMatchObject({
      confirmation: 'freeze-complete-human-approved-gold',
    })
  })

  it('sends lifecycle CAS, reviewer, reason, and explicit delete/restore confirmations', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        ok: true,
        data: { schema: 'model-factory-mf0-selection-chunk-lifecycle/v1' },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    await deleteGoldChunk('generation', 'chunk / 1', 0, 'local-author', '包含序言')
    await restoreGoldChunk('generation', 'chunk / 1', 1, 'local-author', '复核后确认是正文')

    expect(fetchMock.mock.calls[0][0]).toContain('chunk%20%2F%201/delete')
    expect(JSON.parse(String((fetchMock.mock.calls[0][1] as RequestInit).body))).toEqual({
      expected_lifecycle_revision: 0,
      local_reviewer_ref: 'local-author',
      reason: '包含序言',
      confirmation: 'delete-selection-chunk-from-review',
    })
    expect(fetchMock.mock.calls[1][0]).toContain('chunk%20%2F%201/restore')
    expect(JSON.parse(String((fetchMock.mock.calls[1][1] as RequestInit).body))).toEqual({
      expected_lifecycle_revision: 1,
      local_reviewer_ref: 'local-author',
      reason: '复核后确认是正文',
      confirmation: 'restore-selection-chunk-to-review',
    })
  })

  it('preserves structured error identity and request id', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        response(
          {
            ok: false,
            error: {
              code: 'gold_revision_conflict',
              message: 'revision 冲突',
              details: { actual: 4 },
              request_id: 'request-1',
            },
          },
          409,
        ),
      ),
    )
    const error = await fetchGoldOverview('generation').catch((reason) => reason)
    expect(error).toBeInstanceOf(Mf0ApiError)
    expect(error).toMatchObject({
      status: 409,
      code: 'gold_revision_conflict',
      details: { actual: 4 },
      requestId: 'request-1',
    })
  })
})
