import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  createSelectionStudy,
  fetchBlindItem,
  finalizeSelectionStudy,
  saveBlindDecision,
} from './evaluation'

function jsonResponse(data: unknown): Response {
  return new Response(JSON.stringify(data), { status: 200 })
}

describe('MF-0 evaluation API', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('creates the fixed study without accepting a winner', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ ok: true, data: { id: 'study-1' } }),
    )
    await createSelectionStudy('pair/encoded')
    const init = fetchMock.mock.calls[0]?.[1]
    const body = JSON.parse(String(init?.body)) as Record<string, unknown>
    expect(body).toEqual({
      pair_id: 'pair/encoded',
      confirmation: 'create-anonymous-base-model-study',
    })
    expect(body).not.toHaveProperty('winner_candidate_id')
  })

  it('encodes blind paths and sends only anonymous judgments', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse({ ok: true, data: { id: 'study-1' } }))
      .mockResolvedValueOnce(jsonResponse({ ok: true, data: { id: 'study-1' } }))
    await fetchBlindItem('study/one', 3)
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      '/api/v1/mf0/evaluation/studies/study%2Fone/blind-items/3',
    )
    const choices = {
      evidence: 'a',
      subject: 'b',
      over_inference: 'tie',
      classification: 'a',
      granularity: 'b',
      omission: 'tie',
      overall: 'a',
    } as const
    await saveBlindDecision('study/one', 'item/two', choices, '本人')
    const body = JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body)) as Record<string, unknown>
    expect(body).toEqual({ choices, reviewer_ref: '本人' })
    expect(JSON.stringify(body)).not.toContain('qwen')
    expect(JSON.stringify(body)).not.toContain('candidate')
  })

  it('finalizes with a fixed confirmation and no user-selected winner', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ ok: true, data: { id: 'study-1' } }),
    )
    await finalizeSelectionStudy('study-1', '本人')
    const body = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body)) as Record<string, unknown>
    expect(body).toEqual({ reviewer_ref: '本人', confirmation: 'freeze-unblind-and-select' })
  })
})
