import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from './datasets'

const ok = (data: unknown) => new Response(JSON.stringify({ ok: true, data }), {
  status: 200,
  headers: { 'Content-Type': 'application/json' },
})

beforeEach(() => vi.restoreAllMocks())

describe('MF-2 dataset API', () => {
  it('uses explicit record authority confirmations for create, revise and decisions', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockImplementation(() => Promise.resolve(ok({ record: { id: 'record-1' } })))

    await api.createSampleRecord('project / 1', { chunk_id: 'chunk-1', candidate_ids: [] })
    await api.reviseSampleRecord('record/1', { expected_revision_no: 3, candidate_ids: ['candidate-1'] })
    await api.decideSampleRecord('record/1', {
      expected_review_revision: 4,
      decision: 'accepted',
      reason: 'checked',
      local_reviewer_ref: 'local-author',
    })

    expect(fetchMock).toHaveBeenNthCalledWith(1, '/api/v1/projects/project%20%2F%201/sample-records', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ chunk_id: 'chunk-1', candidate_ids: [], confirmation: 'create-sample-record' }),
    }))
    expect(fetchMock).toHaveBeenNthCalledWith(2, '/api/v1/sample-records/record%2F1/revisions', expect.objectContaining({
      body: JSON.stringify({ expected_revision_no: 3, candidate_ids: ['candidate-1'], confirmation: 'revise-sample-record' }),
    }))
    expect(JSON.parse((fetchMock.mock.calls[2]![1] as RequestInit).body as string)).toEqual(expect.objectContaining({
      decision: 'accepted',
      authority_kind: 'human_local',
      confirmation: 'approve-human-local-sample-record',
    }))
  })

  it('separates preview, authoritative eligibility validation, publish and immutable validation', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(ok({ eligibility: { eligible: false } }))
      .mockResolvedValueOnce(ok({ eligibility: { eligible: true } }))
      .mockResolvedValueOnce(ok({ dataset: { id: 'dataset-1' } }))
      .mockResolvedValueOnce(ok({ validation: { result: 'passed' } }))
      .mockResolvedValueOnce(ok({ manifest: { root_sha256: 'a'.repeat(64) } }))

    await api.fetchTrainingDatasetEligibility('project-1', 'plan/1')
    await api.validateTrainingDatasetEligibility('project-1', 'plan/1')
    await api.publishTrainingDataset('project-1', 'plan/1')
    await api.validateTrainingDataset('dataset/1')
    await api.fetchTrainingDatasetManifest('dataset/1')

    expect(fetchMock.mock.calls[0]![0]).toBe('/api/v1/projects/project-1/training-eligibility?partition_plan_id=plan%2F1')
    expect(fetchMock.mock.calls[1]![0]).toBe('/api/v1/projects/project-1/datasets/validate')
    expect(fetchMock.mock.calls[2]![0]).toBe('/api/v1/projects/project-1/datasets/publish')
    expect(fetchMock.mock.calls[3]![0]).toBe('/api/v1/datasets/dataset%2F1/validate')
    expect(fetchMock.mock.calls[4]![0]).toBe('/api/v1/datasets/dataset%2F1/manifest')
    expect(JSON.parse((fetchMock.mock.calls[2]![1] as RequestInit).body as string).confirmation)
      .toBe('publish-immutable-training-dataset')
  })
})
