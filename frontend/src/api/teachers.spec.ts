import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  addTeacherRoleBinding,
  confirmDistillationAttemptFailed,
  createDistillationBatch,
  createTeacherProfile,
  createTeacherProvider,
  discoverTeacherModels,
  fetchAtomAttemptCandidateIds,
  fetchCrossReviewUnit,
  fetchDistillationBatches,
  fetchReviewQueue,
  fetchTeacherProfiles,
  fetchTeacherProviders,
  generateDistillationChunk,
  reconcileDistillationBatch,
  retryCrossReviewUnit,
  runCrossReview,
  transitionDistillationBatch,
} from './teachers'

function response(data: unknown) {
  return new Response(JSON.stringify({ ok: true, data }), {
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('MF-3 teacher API', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('uses model discovery snapshots and never expects the provider response to echo the API key', async () => {
    const provider = {
      id: 'provider-1', name: 'DeepSeek', kind: 'deepseek', deployment: 'remote',
      base_url: 'https://api.deepseek.com/v1', config: {}, has_credential: true,
      enabled: 1, revision: 1, created_at: '', updated_at: '',
    }
    const snapshot = {
      id: 'snapshot-1', provider_profile_id: provider.id, provider_revision: 1,
      resolved_base_url: provider.base_url, models: ['deepseek-chat', 'deepseek-reasoner'],
      models_sha256: 'a'.repeat(64), raw_asset_relpath: 'teacher-assets/catalog/a.json',
      raw_sha256: 'b'.repeat(64), raw_byte_count: 100, discovered_at: '', created_at: '',
    }
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response({ provider }))
      .mockResolvedValueOnce(response({ snapshot }))

    const created = await createTeacherProvider({
      name: 'DeepSeek', kind: 'deepseek', deployment: 'remote', api_key: 'sk-secret',
    })
    const discovered = await discoverTeacherModels(provider.id)

    expect(created).not.toHaveProperty('api_key')
    expect(created).not.toHaveProperty('credential_ref')
    expect(created.has_credential).toBe(true)
    expect(discovered.models).toEqual(['deepseek-chat', 'deepseek-reasoner'])
    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string)).toMatchObject({
      api_key: 'sk-secret',
    })
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({})
  })

  it('maps provider, teacher, batch, role, transition, generation and candidate-jump routes', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
    for (const data of [
      { providers: [] }, { teachers: [] }, { batches: [] }, { teacher: { id: 't1' } },
      { batch: { id: 'b1' } }, { role_binding: { id: 'r1' } },
      { batch: { id: 'b1', state: 'frozen' } }, { attempt: { id: 'a1' } },
      { attempt: { candidates: [{ id: 'c1' }, { id: 'c2' }] } },
    ]) fetchMock.mockResolvedValueOnce(response(data))

    await fetchTeacherProviders()
    await fetchTeacherProfiles()
    await fetchDistillationBatches('project 1')
    await createTeacherProfile({
      provider_profile_id: 'p1', model_snapshot_id: 's1', requested_model: 'm1',
      model_family: 'family-a', temperature: 0.1, max_output_tokens: 4096,
    })
    await createDistillationBatch('project 1', {
      partition_plan_id: 'plan-1', purpose: 'train_candidate', max_calls: 10,
      max_input_tokens: 100, max_output_tokens: 100, max_cost_micros: 100,
      budget_currency: 'CNY', input_cost_micros_per_million: 1,
      output_cost_micros_per_million: 2, max_attempts_per_cell: 2,
    })
    await addTeacherRoleBinding('batch 1', {
      teacher_profile_id: 't1', role: 'candidate_generator', required: true,
    })
    await transitionDistillationBatch('batch 1', 1, 'freeze')
    await generateDistillationChunk('batch 1', { chunk_id: 'chunk-1', role_binding_id: 'r1' })
    expect(await fetchAtomAttemptCandidateIds('atom 1')).toEqual(['c1', 'c2'])

    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/teacher-providers',
      '/api/v1/teacher-profiles',
      '/api/v1/projects/project%201/distillation-batches',
      '/api/v1/teacher-profiles',
      '/api/v1/projects/project%201/distillation-batches',
      '/api/v1/distillation-batches/batch%201/role-bindings',
      '/api/v1/distillation-batches/batch%201/transition',
      '/api/v1/distillation-batches/batch%201/generate',
      '/api/v1/candidate-attempts/atom%201',
    ])
    expect(JSON.parse((fetchMock.mock.calls[6][1] as RequestInit).body as string)).toEqual({
      expected_revision: 1,
      action: 'freeze',
      confirmation: 'freeze-distillation-batch',
    })
  })

  it('maps the cross-review queue, detail, run, retry and reconcile contracts', async () => {
    const unit = {
      id: 'unit-1', batch_id: 'batch-1', target_candidate_id: 'candidate-1',
      state: 'ready_for_human', risk: 'high', risk_reasons: ['classification_disagree'],
      policy_sha256: 'a'.repeat(64), revision: 7, created_at: '',
      candidate: { id: 'candidate-1', title: '归来承诺', atom_kind: 'promise' },
      validator_receipts: [], review_receipts: [], reviewer_attempts: [],
    }
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response({
        items: [unit],
        summary: { total: 1, low: 0, medium: 0, high: 1, ready_for_human: 1, failed: 0, pending: 0 },
      }))
      .mockResolvedValueOnce(response({ unit }))
      .mockResolvedValueOnce(response({ unit }))
      .mockResolvedValueOnce(response({ unit: { ...unit, revision: 8 } }))
      .mockResolvedValueOnce(response({ batch: { id: 'batch-1', state: 'running' } }))

    const queue = await fetchReviewQueue('batch 1', { risk: 'high', state: 'ready_for_human' })
    expect(queue.items[0]?.target_candidate_id).toBe('candidate-1')
    expect(queue.summary.high).toBe(1)
    expect((await fetchCrossReviewUnit('unit 1')).id).toBe('unit-1')
    await runCrossReview('batch 1', { candidate_id: 'candidate-1', request_id: 'review-1' })
    await retryCrossReviewUnit('unit 1', { request_id: 'retry-1' })
    await reconcileDistillationBatch('batch 1')

    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/distillation-batches/batch%201/review-queue?risk=high&state=ready_for_human',
      '/api/v1/cross-review-units/unit%201',
      '/api/v1/distillation-batches/batch%201/cross-reviews',
      '/api/v1/cross-review-units/unit%201/retry',
      '/api/v1/distillation-batches/batch%201/reconcile',
    ])
    expect(JSON.parse((fetchMock.mock.calls[2][1] as RequestInit).body as string)).toEqual({
      candidate_id: 'candidate-1', request_id: 'review-1',
    })
    expect(JSON.parse((fetchMock.mock.calls[3][1] as RequestInit).body as string)).toEqual({
      request_id: 'retry-1',
    })
    expect(JSON.parse((fetchMock.mock.calls[4][1] as RequestInit).body as string)).toEqual({})
  })

  it('resolves an unknown attempt only through the explicit confirmed-failed API helper', async () => {
    const attempt = { id: 'attempt-1', state: 'failed', error_code: 'outcome_confirmed_failed' }
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(response({ attempt }))

    const resolved = await confirmDistillationAttemptFailed(
      'attempt 1',
      '用户核对后确认该远端请求未成功',
    )

    expect(resolved).toEqual(attempt)
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      '/api/v1/distillation-attempts/attempt%201/resolve-outcome',
    )
    expect((fetchMock.mock.calls[0]?.[1] as RequestInit).method).toBe('POST')
    expect(JSON.parse((fetchMock.mock.calls[0]?.[1] as RequestInit).body as string)).toEqual({
      decision: 'confirmed_failed',
      reason: '用户核对后确认该远端请求未成功',
    })
  })
})
