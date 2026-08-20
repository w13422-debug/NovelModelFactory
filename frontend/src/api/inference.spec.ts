import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  Mf0InferenceApiError,
  createInferencePair,
  fetchInferencePair,
  fetchInferencePairs,
  fetchInferenceReadiness,
  submitInferenceCandidate,
} from './inference'

afterEach(() => vi.unstubAllGlobals())

function response(data: unknown, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: () => Promise.resolve(JSON.stringify(data)),
  }
}

describe('MF-0 real inference API', () => {
  it('URL-encodes the selected AutoDL profile for readiness', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ ok: true, data: { ready: false } }))
    vi.stubGlobal('fetch', fetchMock)

    await fetchInferenceReadiness('profile with/slash')

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/mf0/inference/readiness?profile_id=profile%20with%2Fslash',
      expect.objectContaining({ headers: expect.objectContaining({ Accept: 'application/json' }) }),
    )
  })

  it('creates a pair with immutable selection inputs and explicit real-run confirmation', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ ok: true, data: { id: 'pair-1' } }))
    vi.stubGlobal('fetch', fetchMock)

    await createInferencePair({
      profile_id: 'profile-1',
      selection_generation_id: 'selection-1',
      gold_generation_id: 'gold-1',
    })

    const [path, request] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(path).toBe('/api/v1/mf0/inference/pairs')
    expect(request.method).toBe('POST')
    expect(JSON.parse(String(request.body))).toEqual({
      profile_id: 'profile-1',
      selection_generation_id: 'selection-1',
      gold_generation_id: 'gold-1',
      confirmation: 'run-real-base-model-selection',
    })
  })

  it('lists pairs and reads a URL-encoded pair id', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ ok: true, data: { pairs: [{ id: 'pair-1' }] } }))
      .mockResolvedValueOnce(response({ ok: true, data: { id: 'pair-1' } }))
    vi.stubGlobal('fetch', fetchMock)

    await expect(fetchInferencePairs()).resolves.toEqual([{ id: 'pair-1' }])
    await fetchInferencePair('pair with/slash')

    expect(fetchMock.mock.calls[1][0]).toBe('/api/v1/mf0/inference/pairs/pair%20with%2Fslash')
  })

  it('submits one fixed candidate and only reuses request_id when supplied', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(response({ ok: true, data: { id: 'pair-1', runs: [] } }))
    vi.stubGlobal('fetch', fetchMock)

    await submitInferenceCandidate('pair/1', 'qwen3/8b')
    await submitInferenceCandidate('pair/1', 'qwen3/8b', 'request-1')

    expect(fetchMock.mock.calls[0][0]).toBe(
      '/api/v1/mf0/inference/pairs/pair%2F1/candidates/qwen3%2F8b/submit',
    )
    expect(JSON.parse(String((fetchMock.mock.calls[0][1] as RequestInit).body))).toEqual({})
    expect(JSON.parse(String((fetchMock.mock.calls[1][1] as RequestInit).body))).toEqual({
      request_id: 'request-1',
    })
  })

  it('preserves structured API error identity', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        response(
          {
            ok: false,
            error: {
              code: 'inference_not_ready',
              message: '真实推理门禁未通过',
              details: { gate: 'gold_frozen' },
              request_id: 'request-2',
            },
          },
          409,
        ),
      ),
    )

    const error = await fetchInferenceReadiness('profile').catch((reason) => reason)
    expect(error).toBeInstanceOf(Mf0InferenceApiError)
    expect(error).toMatchObject({
      status: 409,
      code: 'inference_not_ready',
      details: { gate: 'gold_frozen' },
      requestId: 'request-2',
    })
  })
})
