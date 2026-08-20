import { mf1Request } from './projects'

export type Mf1CandidateOrigin = 'manual' | 'single_teacher_stub'
export type Mf1CandidateAttemptState = 'raw' | 'parse_failed' | 'parsed' | 'bound'
export type Mf1CandidateBindingStatus = 'exact_unique' | 'exact_ambiguous' | 'not_found' | 'manual'
export type Mf1CandidateReviewState = 'pending' | 'accepted' | 'rejected'
export type Mf1CandidateDecision = 'accepted' | 'rejected' | 'revoked'
export type Mf1AtomKind =
  | 'dialogue'
  | 'character_voice'
  | 'action'
  | 'signature_action'
  | 'decision'
  | 'promise'
  | 'concealment'
  | 'inner_monologue'
  | 'emotion'
  | 'relationship_change'
  | 'conflict'
  | 'setup'
  | 'foreshadow'
  | 'payoff'
  | 'suspense'
  | 'hook'
  | 'climax'
  | 'rhythm'
  | 'description'
  | 'scene_turn'
  | 'other'

export interface Mf1SubjectMention {
  name: string
  role: 'speaker' | 'actor' | 'target' | 'observer'
}

export interface Mf1AtomPayload {
  atom_kind: Mf1AtomKind
  title: string
  observation: string
  interpretation: string
  applicability: string
  limitations: string
  model_quote: string
  paragraph_id_hint: string
  subject_mentions: Mf1SubjectMention[]
  observation_confidence: 'confirmed' | 'uncertain' | 'conflict'
  interpretation_confidence: 'inferred' | 'uncertain' | 'conflict'
  [key: string]: unknown
}

export interface Mf1EvidenceAnchor {
  document_id: string
  paragraph_id: string
  char_start: number
  char_end: number
  source_quote: string
  source_quote_sha256?: string
  binding_ordinal?: number
  method?: 'exact' | 'manual'
  score?: number
}

export interface Mf1CandidateAttempt {
  id: string
  project_id: string
  document_id: string
  chunk_id: string
  origin: Mf1CandidateOrigin
  model_ref: string
  state: Mf1CandidateAttemptState
  raw_response: string
  parsed_response: unknown
  parse_error_code: string | null
  parse_error: unknown
  created_at?: string
}

export interface Mf1CandidateDecisionRecord {
  id: string
  decision: Mf1CandidateDecision
  reason: string
  local_reviewer_ref: string
  expected_review_revision: number
  created_at?: string
}

export interface Mf1CandidateSummary {
  id: string
  attempt_id: string
  project_id: string
  document_id: string
  chunk_id: string
  root_id: string
  parent_revision_id: string | null
  revision_no: number
  ordinal: number
  binding_status: Mf1CandidateBindingStatus
  review_state: Mf1CandidateReviewState
  review_revision: number
  title: string
  atom_kind: Mf1AtomKind | ''
  is_current?: boolean
  created_at?: string
}

export interface Mf1CandidateDetail extends Mf1CandidateSummary {
  payload: Mf1AtomPayload | Record<string, unknown>
  attempt: Mf1CandidateAttempt | null
  bindings: Mf1EvidenceAnchor[]
  evidence: Mf1EvidenceAnchor[]
  lineage: Mf1CandidateSummary[]
  decisions: Mf1CandidateDecisionRecord[]
}

export interface Mf1CandidateAttemptInput {
  document_id: string
  chunk_id: string
  origin: Mf1CandidateOrigin
  model_ref: string
  raw_response: string
}

export interface Mf1CandidateAttemptResult {
  attempt: Mf1CandidateAttempt
  candidates: Mf1CandidateSummary[]
}

export interface Mf1CandidateFilters {
  binding_status?: Mf1CandidateBindingStatus | ''
  review_state?: Mf1CandidateReviewState | ''
}

type JsonRecord = Record<string, unknown>

function record(value: unknown): JsonRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as JsonRecord
    : {}
}

function array(value: unknown): unknown[] {
  return Array.isArray(value) ? value : []
}

function text(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback
}

function integer(value: unknown, fallback = 0): number {
  return typeof value === 'number' && Number.isInteger(value) ? value : fallback
}

function decimal(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined
}

function candidateEnvelope(value: unknown): unknown {
  const data = record(value)
  return data.candidate ?? data.detail ?? value
}

function normalizeAttempt(value: unknown): Mf1CandidateAttempt {
  const item = record(value)
  return {
    id: text(item.id ?? item.attempt_id),
    project_id: text(item.project_id),
    document_id: text(item.document_id),
    chunk_id: text(item.chunk_id),
    origin: text(item.origin, 'manual') as Mf1CandidateOrigin,
    model_ref: text(item.model_ref),
    state: text(item.state ?? item.attempt_state, 'raw') as Mf1CandidateAttemptState,
    raw_response: text(item.raw_response ?? item.raw),
    parsed_response: item.parsed_response ?? item.parsed ?? null,
    parse_error_code: text(item.parse_error_code) || null,
    parse_error: item.parse_error ?? null,
    created_at: text(item.created_at) || undefined,
  }
}

export function normalizeEvidenceAnchor(value: unknown): Mf1EvidenceAnchor {
  const item = record(value)
  const nested = record(item.binding)
  const source = Object.keys(nested).length ? { ...item, ...nested } : item
  return {
    document_id: text(source.document_id),
    paragraph_id: text(source.paragraph_id),
    char_start: integer(source.char_start ?? source.start_cp),
    char_end: integer(source.char_end ?? source.end_cp),
    source_quote: text(source.source_quote ?? source.quote ?? source.text ?? source.model_quote),
    source_quote_sha256: text(source.source_quote_sha256 ?? source.quote_sha256) || undefined,
    binding_ordinal: Number.isInteger(source.binding_ordinal ?? source.ordinal)
      ? Number(source.binding_ordinal ?? source.ordinal)
      : undefined,
    method: (text(source.method) || undefined) as Mf1EvidenceAnchor['method'],
    score: decimal(source.score),
  }
}

function candidatePayload(value: JsonRecord): Record<string, unknown> {
  return record(value.payload ?? value.parsed_payload ?? value.item)
}

export function normalizeCandidateSummary(value: unknown): Mf1CandidateSummary {
  const item = record(candidateEnvelope(value))
  const payload = candidatePayload(item)
  return {
    id: text(item.id ?? item.candidate_id),
    attempt_id: text(item.attempt_id),
    project_id: text(item.project_id),
    document_id: text(item.document_id),
    chunk_id: text(item.chunk_id),
    root_id: text(item.root_id),
    parent_revision_id: text(item.parent_revision_id) || null,
    revision_no: integer(item.revision_no ?? item.revision, 1),
    ordinal: integer(item.ordinal),
    binding_status: text(item.binding_status, 'not_found') as Mf1CandidateBindingStatus,
    review_state: text(item.review_state, 'pending') as Mf1CandidateReviewState,
    review_revision: integer(item.review_revision, 1),
    title: text(item.title ?? payload.title),
    atom_kind: text(item.atom_kind ?? payload.atom_kind) as Mf1AtomKind | '',
    is_current: typeof item.is_current === 'boolean' ? item.is_current : undefined,
    created_at: text(item.created_at) || undefined,
  }
}

function normalizeDecision(value: unknown): Mf1CandidateDecisionRecord {
  const item = record(value)
  return {
    id: text(item.id ?? item.decision_id),
    decision: text(item.decision, 'revoked') as Mf1CandidateDecision,
    reason: text(item.reason),
    local_reviewer_ref: text(item.local_reviewer_ref ?? item.reviewer_ref),
    expected_review_revision: integer(item.expected_review_revision ?? item.review_revision, 1),
    created_at: text(item.created_at) || undefined,
  }
}

export function normalizeCandidateDetail(value: unknown): Mf1CandidateDetail {
  const outer = record(value)
  const item = record(candidateEnvelope(value))
  const summary = normalizeCandidateSummary(item)
  const bindingValues = array(item.bindings ?? item.binding_candidates ?? outer.bindings)
  const evidenceValues = array(item.evidence ?? outer.evidence)
  const lineageValues = array(item.lineage ?? item.revisions ?? outer.lineage ?? outer.revisions)
  const decisionValues = array(item.decisions ?? outer.decisions)
  const attemptValue = item.attempt ?? outer.attempt
  const withDocument = (anchor: unknown): Mf1EvidenceAnchor => {
    const normalized = normalizeEvidenceAnchor(anchor)
    return normalized.document_id ? normalized : { ...normalized, document_id: summary.document_id }
  }
  return {
    ...summary,
    payload: candidatePayload(item),
    attempt: attemptValue ? normalizeAttempt(attemptValue) : null,
    bindings: bindingValues.map(withDocument),
    evidence: evidenceValues.map(withDocument),
    lineage: lineageValues.map(normalizeCandidateSummary),
    decisions: decisionValues.map(normalizeDecision),
  }
}

function candidatePath(candidateId: string): string {
  return `/api/v1/candidates/${encodeURIComponent(candidateId)}`
}

export async function importCandidateAttempt(
  projectId: string,
  input: Mf1CandidateAttemptInput,
): Promise<Mf1CandidateAttemptResult> {
  const data = await mf1Request<unknown>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/candidate-attempts`,
    { method: 'POST', body: JSON.stringify(input) },
  )
  const envelope = record(data)
  const attemptValue = envelope.attempt ?? data
  const attemptEnvelope = record(attemptValue)
  return {
    attempt: normalizeAttempt(attemptValue),
    candidates: array(envelope.candidates ?? attemptEnvelope.candidates).map(normalizeCandidateSummary),
  }
}

export async function fetchProjectCandidates(
  projectId: string,
  filters: Mf1CandidateFilters = {},
): Promise<Mf1CandidateSummary[]> {
  const query = new URLSearchParams()
  if (filters.binding_status) query.set('binding_status', filters.binding_status)
  if (filters.review_state) query.set('review_state', filters.review_state)
  const suffix = query.size ? `?${query.toString()}` : ''
  const data = await mf1Request<unknown>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/candidates${suffix}`,
  )
  const envelope = record(data)
  return array(envelope.candidates ?? data).map(normalizeCandidateSummary)
}

export async function fetchCandidate(candidateId: string): Promise<Mf1CandidateDetail> {
  return normalizeCandidateDetail(await mf1Request<unknown>(candidatePath(candidateId)))
}

export async function fetchCandidateEvidence(candidateId: string): Promise<Mf1EvidenceAnchor[]> {
  const data = await mf1Request<unknown>(`${candidatePath(candidateId)}/evidence`)
  const envelope = record(data)
  return array(envelope.evidence ?? data).map(normalizeEvidenceAnchor)
}

export async function selectCandidateBinding(
  candidateId: string,
  expectedRevisionNo: number,
  bindingOrdinal: number,
): Promise<Mf1CandidateDetail> {
  const data = await mf1Request<unknown>(`${candidatePath(candidateId)}/binding-selection`, {
    method: 'POST',
    body: JSON.stringify({
      expected_revision_no: expectedRevisionNo,
      binding_ordinal: bindingOrdinal,
    }),
  })
  return normalizeCandidateDetail(data)
}

export async function createCandidateRevision(
  candidateId: string,
  expectedRevisionNo: number,
  payload: Record<string, unknown>,
): Promise<Mf1CandidateDetail> {
  const data = await mf1Request<unknown>(`${candidatePath(candidateId)}/revisions`, {
    method: 'POST',
    body: JSON.stringify({ expected_revision_no: expectedRevisionNo, payload }),
  })
  return normalizeCandidateDetail(data)
}

export async function decideCandidate(
  candidateId: string,
  expectedReviewRevision: number,
  decision: Mf1CandidateDecision,
  reason: string,
  localReviewerRef: string,
): Promise<Mf1CandidateDetail> {
  const data = await mf1Request<unknown>(`${candidatePath(candidateId)}/decisions`, {
    method: 'POST',
    body: JSON.stringify({
      expected_review_revision: expectedReviewRevision,
      decision,
      reason,
      authority_kind: 'human_local',
      local_reviewer_ref: localReviewerRef,
      ...(decision === 'accepted' ? { confirmation: 'accept-human-local-candidate' } : {}),
    }),
  })
  return normalizeCandidateDetail(data)
}
