import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  createCandidateRevision,
  decideCandidate,
  fetchCandidate,
  fetchCandidateEvidence,
  fetchProjectCandidates,
  importCandidateAttempt,
  selectCandidateBinding,
} from './candidates'

function response(data: unknown) {
  return new Response(JSON.stringify({ ok: true, data }), {
    headers: { 'Content-Type': 'application/json' },
  })
}

const summary = {
  id: 'candidate-1',
  attempt_id: 'attempt-1',
  project_id: 'project-1',
  document_id: 'doc-1',
  chunk_id: 'chunk-1',
  root_id: 'root-1',
  parent_revision_id: null,
  revision_no: 1,
  ordinal: 0,
  binding_status: 'exact_ambiguous',
  review_state: 'pending',
  review_revision: 3,
  payload: { atom_kind: 'decision', title: '作出选择', model_quote: '他答应了。' },
}

describe('MF-1B candidate API', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('maps attempt, filtered list, detail and evidence endpoints with normalized envelopes', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response({
        attempt: {
          id: 'attempt-1', project_id: 'project-1', document_id: 'doc-1', chunk_id: 'chunk-1',
          origin: 'manual', model_ref: '', state: 'bound', raw_response: '{}', parsed_response: {},
          candidates: [summary],
        },
      }))
      .mockResolvedValueOnce(response({ candidates: [summary] }))
      .mockResolvedValueOnce(response({ candidate: {
        ...summary,
        attempt: { id: 'attempt-1', state: 'bound', origin: 'manual', raw: '{"items":[]}' },
        binding_candidates: [{
          ordinal: 1, paragraph_id: 'p-1', start_cp: 10, end_cp: 15,
          quote: '他答应了。', quote_sha256: 'a'.repeat(64), method: 'exact', score: 1,
        }],
        revisions: [summary],
      } }))
      .mockResolvedValueOnce(response({ evidence: [{
        binding_ordinal: 1, document_id: 'doc-1', paragraph_id: 'p-1', char_start: 10,
        char_end: 15, source_quote: '他答应了。',
      }] }))

    const imported = await importCandidateAttempt('project / 1', {
      document_id: 'doc-1',
      chunk_id: 'chunk-1',
      origin: 'manual',
      model_ref: '',
      raw_response: '{"schema":"book-atom-candidate/v1","items":[]}',
    })
    const listed = await fetchProjectCandidates('project / 1', {
      binding_status: 'exact_ambiguous',
      review_state: 'pending',
    })
    const detail = await fetchCandidate('candidate / 1')
    const evidence = await fetchCandidateEvidence('candidate / 1')

    expect(imported.attempt.state).toBe('bound')
    expect(listed[0]).toMatchObject({ title: '作出选择', atom_kind: 'decision' })
    expect(detail.bindings[0]).toMatchObject({
      binding_ordinal: 1,
      document_id: 'doc-1',
      char_start: 10,
      source_quote: '他答应了。',
    })
    expect(detail.lineage).toHaveLength(1)
    expect(evidence[0].paragraph_id).toBe('p-1')
    expect(fetchMock.mock.calls.map(([path, init]) => [path, (init as RequestInit | undefined)?.method ?? 'GET'])).toEqual([
      ['/api/v1/projects/project%20%2F%201/candidate-attempts', 'POST'],
      ['/api/v1/projects/project%20%2F%201/candidates?binding_status=exact_ambiguous&review_state=pending', 'GET'],
      ['/api/v1/candidates/candidate%20%2F%201', 'GET'],
      ['/api/v1/candidates/candidate%20%2F%201/evidence', 'GET'],
    ])
    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string)).toEqual({
      document_id: 'doc-1',
      chunk_id: 'chunk-1',
      origin: 'manual',
      model_ref: '',
      raw_response: '{"schema":"book-atom-candidate/v1","items":[]}',
    })
  })

  it('sends exact optimistic-concurrency bodies for binding, revision and decisions', async () => {
    const returned = { candidate: { ...summary, binding_status: 'manual', review_revision: 4 } }
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response(returned))
      .mockResolvedValueOnce(response(returned))
      .mockResolvedValueOnce(response(returned))

    await selectCandidateBinding('candidate-1', 3, 7)
    await createCandidateRevision('candidate-1', 4, { ...summary.payload, title: '人工修订' })
    await decideCandidate('candidate-1', 5, 'revoked', '证据需重审', 'local-reviewer')

    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/candidates/candidate-1/binding-selection',
      '/api/v1/candidates/candidate-1/revisions',
      '/api/v1/candidates/candidate-1/decisions',
    ])
    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string)).toEqual({
      expected_revision_no: 3,
      binding_ordinal: 7,
    })
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      expected_revision_no: 4,
      payload: { ...summary.payload, title: '人工修订' },
    })
    expect(JSON.parse((fetchMock.mock.calls[2][1] as RequestInit).body as string)).toEqual({
      expected_review_revision: 5,
      decision: 'revoked',
      reason: '证据需重审',
      authority_kind: 'human_local',
      local_reviewer_ref: 'local-reviewer',
    })
  })

  it('binds an accepted decision to explicit human-local authority and confirmation', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(response({ candidate: summary }))
    await decideCandidate('candidate-1', 3, 'accepted', '证据成立', 'reviewer-1')
    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string)).toEqual({
      expected_review_revision: 3,
      decision: 'accepted',
      reason: '证据成立',
      authority_kind: 'human_local',
      local_reviewer_ref: 'reviewer-1',
      confirmation: 'accept-human-local-candidate',
    })
  })

  it('preserves schema-validation diagnostic arrays on parse-failed attempts', async () => {
    const diagnostics = [{ location: ['items', 0, 'title'], message: 'Field required' }]
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(response({
      attempt: {
        id: 'attempt-failed',
        project_id: 'project-1',
        document_id: 'doc-1',
        chunk_id: 'chunk-1',
        origin: 'manual',
        model_ref: '',
        state: 'parse_failed',
        raw_response: '{}',
        parsed_response: null,
        parse_error_code: 'candidate_response_schema_invalid',
        parse_error: diagnostics,
        candidates: [],
      },
    }))

    await expect(importCandidateAttempt('project-1', {
      document_id: 'doc-1',
      chunk_id: 'chunk-1',
      origin: 'manual',
      model_ref: '',
      raw_response: '{}',
    })).resolves.toMatchObject({ attempt: { parse_error: diagnostics }, candidates: [] })
  })
})
