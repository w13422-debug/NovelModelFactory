export type GoldChunkState = 'unstarted' | 'draft' | 'approved' | 'deleted'
export type GoldImportance = 'critical' | 'normal'
export type GoldSubjectRole = 'speaker' | 'actor' | 'target' | 'observer'

export interface GoldSubjectMention {
  name: string
  role: GoldSubjectRole
}

export interface GoldItemDraft {
  atom_kind:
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
  title: string
  observation: string
  interpretation: string
  applicability: string
  limitations: string
  model_quote: string
  paragraph_id: string
  paragraph_offset_start: number
  subject_mentions: GoldSubjectMention[]
  observation_confidence: 'confirmed' | 'uncertain' | 'conflict'
  interpretation_confidence: 'inferred' | 'uncertain' | 'conflict'
  importance: GoldImportance
  importance_reason: string
}

export interface GoldRecordSummary {
  record_id: string
  revision: number
  items_count: number
  approved_items_count: number
  state: 'draft' | 'approved'
  decision_id: string | null
  reviewer_ref: string | null
  approved_at: string | null
  created_at: string
  target_sha256?: string
  items?: GoldItemDraft[]
}

export interface GoldChunkLifecycle {
  state: 'active' | 'deleted'
  revision: number
  reason: string | null
  reviewer_ref: string | null
  changed_at: string | null
}

export interface GoldChunkSummary {
  chunk_id: string
  work_id: string
  work_title: string
  work_author: string
  work_ordinal: number
  ordinal: number
  paragraph_count: number
  state: GoldChunkState
  record: GoldRecordSummary | null
  lifecycle: GoldChunkLifecycle
}

export interface GoldProgress {
  total: number
  active_total: number
  deleted: number
  replacement_required: number
  approved: number
  draft: number
  unstarted: number
  ready_to_freeze: boolean
  empty_approved: number
  nonempty_approved: number
  approved_items: number
  critical_items: number
  normal_items: number
}

export interface FrozenGoldGeneration {
  gold_generation_id: string
  state: 'frozen'
  validation_status: 'valid' | 'corrupt'
  record_count: number
  item_count: number
  root_sha256: string
  manifest_sha256: string
  manifest_path: string
  reviewer_ref: string
  created_at: string
}

export interface GoldOverview {
  schema: 'model-factory-mf0-selection-gold-overview/v1'
  selection_generation_id: string
  selection_root_sha256: string
  contract_status: 'current'
  progress: GoldProgress
  next_unapproved_chunk_id: string | null
  chunks: GoldChunkSummary[]
  deleted_chunks: GoldChunkSummary[]
  frozen_generations: FrozenGoldGeneration[]
}

export interface GoldParagraph {
  paragraph_id: string
  start_cp: number
  end_cp: number
  quote_sha256: string
  text: string
}

export interface GoldChunkDetail {
  schema: 'model-factory-mf0-selection-gold-chunk/v1'
  selection_generation_id: string
  selection_root_sha256: string
  lifecycle: GoldChunkLifecycle
  chunk: {
    chunk_id: string
    work_id: string
    work_title: string
    work_author: string
    work_ordinal: number
    start_cp: number
    end_cp: number
    paragraphs: GoldParagraph[]
  }
  current_record: GoldRecordSummary | null
  revisions: GoldRecordSummary[]
}

export interface GoldChunkLifecycleResult {
  schema: 'model-factory-mf0-selection-chunk-lifecycle/v1'
  selection_generation_id: string
  selection_root_sha256: string
  chunk_id: string
  work_id: string
  lifecycle: GoldChunkLifecycle
}

export interface FrozenGoldResult {
  schema: 'model-factory-mf0-selection-gold-validation/v1'
  status: 'pass'
  gold_generation_id: string
  selection_generation_id: string
  root_sha256: string
  manifest_sha256: string
  manifest_path: string
  record_count: number
  item_count: number
}

interface ApiProblem {
  code?: string
  message?: string
  details?: unknown
  request_id?: string
}

interface ApiEnvelope<T> {
  ok: boolean
  data?: T
  error?: ApiProblem
}

export class Mf0ApiError extends Error {
  readonly status: number
  readonly code: string
  readonly details: unknown
  readonly requestId: string | null

  constructor(status: number, problem?: ApiProblem) {
    super(problem?.message ?? `本地服务返回 HTTP ${status}`)
    this.name = 'Mf0ApiError'
    this.status = status
    this.code = problem?.code ?? 'unknown_error'
    this.details = problem?.details
    this.requestId = problem?.request_id ?? null
  }
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: {
      Accept: 'application/json',
      ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
      ...init?.headers,
    },
  })
  const raw = await response.text()
  let envelope: ApiEnvelope<T>
  try {
    envelope = JSON.parse(raw) as ApiEnvelope<T>
  } catch {
    throw new Mf0ApiError(response.status, { message: '本地服务返回了无法解析的响应' })
  }
  if (!response.ok || !envelope.ok) throw new Mf0ApiError(response.status, envelope.error)
  if (envelope.data === undefined) {
    throw new Mf0ApiError(response.status, {
      code: 'malformed_success_envelope',
      message: '本地服务成功响应缺少数据',
    })
  }
  return envelope.data
}

function generationPath(generationId: string): string {
  return `/api/v1/mf0/selection/generations/${encodeURIComponent(generationId)}/gold`
}

export function fetchGoldOverview(generationId: string): Promise<GoldOverview> {
  return requestJson<GoldOverview>(generationPath(generationId))
}

export function fetchGoldChunk(generationId: string, chunkId: string): Promise<GoldChunkDetail> {
  return requestJson<GoldChunkDetail>(
    `${generationPath(generationId)}/chunks/${encodeURIComponent(chunkId)}`,
  )
}

export function deleteGoldChunk(
  generationId: string,
  chunkId: string,
  expectedLifecycleRevision: number,
  reviewerRef: string,
  reason: string,
): Promise<GoldChunkLifecycleResult> {
  return requestJson<GoldChunkLifecycleResult>(
    `${generationPath(generationId)}/chunks/${encodeURIComponent(chunkId)}/delete`,
    {
      method: 'POST',
      body: JSON.stringify({
        expected_lifecycle_revision: expectedLifecycleRevision,
        local_reviewer_ref: reviewerRef,
        reason,
        confirmation: 'delete-selection-chunk-from-review',
      }),
    },
  )
}

export function restoreGoldChunk(
  generationId: string,
  chunkId: string,
  expectedLifecycleRevision: number,
  reviewerRef: string,
  reason: string,
): Promise<GoldChunkLifecycleResult> {
  return requestJson<GoldChunkLifecycleResult>(
    `${generationPath(generationId)}/chunks/${encodeURIComponent(chunkId)}/restore`,
    {
      method: 'POST',
      body: JSON.stringify({
        expected_lifecycle_revision: expectedLifecycleRevision,
        local_reviewer_ref: reviewerRef,
        reason,
        confirmation: 'restore-selection-chunk-to-review',
      }),
    },
  )
}

export function saveGoldRecord(
  generationId: string,
  chunkId: string,
  expectedCurrentRevision: number,
  items: GoldItemDraft[],
): Promise<GoldChunkDetail> {
  return requestJson<GoldChunkDetail>(
    `${generationPath(generationId)}/chunks/${encodeURIComponent(chunkId)}/records`,
    {
      method: 'POST',
      body: JSON.stringify({
        expected_current_revision: expectedCurrentRevision,
        items,
      }),
    },
  )
}

export function approveGoldRecord(
  generationId: string,
  recordId: string,
  reviewerRef: string,
  empty: boolean,
): Promise<GoldChunkDetail> {
  return requestJson<GoldChunkDetail>(
    `${generationPath(generationId)}/records/${encodeURIComponent(recordId)}/approve`,
    {
      method: 'POST',
      body: JSON.stringify({
        local_reviewer_ref: reviewerRef,
        confirmation: empty
          ? 'approve-human-local-empty-gold-record'
          : 'approve-human-local-gold-record',
      }),
    },
  )
}

export function freezeGoldGeneration(
  generationId: string,
  reviewerRef: string,
): Promise<FrozenGoldResult> {
  return requestJson<FrozenGoldResult>(`${generationPath(generationId)}/freeze`, {
    method: 'POST',
    body: JSON.stringify({
      local_reviewer_ref: reviewerRef,
      confirmation: 'freeze-complete-human-approved-gold',
    }),
  })
}
