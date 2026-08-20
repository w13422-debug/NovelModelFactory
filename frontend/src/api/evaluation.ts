export type BlindChoice = 'a' | 'b' | 'tie'
export type BlindSelectionStudyState = 'reviewing' | 'finalizing'

export interface SelectionGateResult {
  ordinal: number
  metric: string
  bound: string
  operator: string
  threshold: number
  value: number | null
  applicable: boolean
  passed: boolean
}

/** Candidate identity is disclosed only by a finalized, server-authored report. */
export interface UnblindedSelectionReport {
  schema: string
  state: 'finalized'
  selected_candidate_id: 'qwen25-7b-instruct' | 'qwen3-8b-nonthinking'
  qwen3_replaces_baseline: boolean
  decision_reason:
    | 'all_preregistered_replacement_gates_passed'
    | 'fallback_gate_failed_or_insufficient'
  gate_results: SelectionGateResult[]
  score_receipt_sha256: string
  blind_receipt_sha256: string
  caveat: string
  root_sha256: string
}

interface SelectionStudyBase {
  schema: string
  id: string
  pair_id: string
  score_ready: boolean
  score_receipt_sha256: string
  primary_required: number
  primary_decided: number
  control_required: number
  control_decided: number
  total_items: number
  total_decided: number
  next_pending_ordinal: number | null
  can_finalize: boolean
  created_at: string
}

/** This shape is safe to use while the A/B review remains blinded. */
export interface BlindSelectionStudy extends SelectionStudyBase {
  state: BlindSelectionStudyState
  finalized_at: null
  report: null
}

/** Candidate identity becomes available only after the backend freezes and unblinds the study. */
export interface FinalizedSelectionStudy extends SelectionStudyBase {
  state: 'finalized'
  finalized_at: string
  report: UnblindedSelectionReport
}

export type SelectionStudy = BlindSelectionStudy | FinalizedSelectionStudy

export interface BlindView {
  error_code?: string | null
  items: Array<{
    ordinal: number
    atom_kind: string
    title: string
    observation: string
    model_quote: string
    subject_mentions: Array<{ name: string; role: string }>
    binding: {
      state: 'resolved' | 'ambiguous' | 'not_found'
      paragraph_id: string | null
      start_cp: number | null
      end_cp: number | null
    }
  }>
}

export interface BlindItem {
  schema: string
  study_id: string
  id: string
  ordinal: number
  total_items: number
  source: {
    work_id: string
    chunk_id: string
    paragraphs: Array<{
      paragraph_id: string
      start_cp: number
      end_cp: number
      text: string
    }>
  }
  a: BlindView
  b: BlindView
  decision: null | {
    choices: BlindChoices
    reviewer_ref: string
  }
  blind: true
}

export interface BlindChoices {
  evidence: BlindChoice
  subject: BlindChoice
  over_inference: BlindChoice
  classification: BlindChoice
  granularity: BlindChoice
  omission: BlindChoice
  overall: BlindChoice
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

export class EvaluationApiError extends Error {
  readonly status: number
  readonly code: string
  readonly details: unknown

  constructor(status: number, problem?: ApiProblem) {
    super(problem?.message ?? `本地服务返回 HTTP ${status}`)
    this.name = 'EvaluationApiError'
    this.status = status
    this.code = problem?.code ?? 'unknown_error'
    this.details = problem?.details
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
    throw new EvaluationApiError(response.status, {
      code: 'invalid_json_response',
      message: '本地服务返回了无法解析的响应',
    })
  }
  if (!response.ok || !envelope.ok || envelope.data === undefined) {
    throw new EvaluationApiError(response.status, envelope.error)
  }
  return envelope.data
}

const STUDIES_PATH = '/api/v1/mf0/evaluation/studies'

export function fetchSelectionStudies(): Promise<SelectionStudy[]> {
  return requestJson<{ studies: SelectionStudy[] }>(STUDIES_PATH).then(({ studies }) => studies)
}

export function createSelectionStudy(pairId: string): Promise<SelectionStudy> {
  return requestJson<SelectionStudy>(STUDIES_PATH, {
    method: 'POST',
    body: JSON.stringify({
      pair_id: pairId,
      confirmation: 'create-anonymous-base-model-study',
    }),
  })
}

export function fetchSelectionStudy(studyId: string): Promise<SelectionStudy> {
  return requestJson<SelectionStudy>(`${STUDIES_PATH}/${encodeURIComponent(studyId)}`)
}

export function fetchBlindItem(studyId: string, ordinal: number): Promise<BlindItem> {
  return requestJson<BlindItem>(
    `${STUDIES_PATH}/${encodeURIComponent(studyId)}/blind-items/${ordinal}`,
  )
}

export function saveBlindDecision(
  studyId: string,
  itemId: string,
  choices: BlindChoices,
  reviewerRef: string,
): Promise<SelectionStudy> {
  return requestJson<SelectionStudy>(
    `${STUDIES_PATH}/${encodeURIComponent(studyId)}/blind-items/${encodeURIComponent(itemId)}/decision`,
    {
      method: 'PUT',
      body: JSON.stringify({ choices, reviewer_ref: reviewerRef }),
    },
  )
}

export function finalizeSelectionStudy(
  studyId: string,
  reviewerRef: string,
): Promise<SelectionStudy> {
  return requestJson<SelectionStudy>(`${STUDIES_PATH}/${encodeURIComponent(studyId)}/finalize`, {
    method: 'POST',
    body: JSON.stringify({
      reviewer_ref: reviewerRef,
      confirmation: 'freeze-unblind-and-select',
    }),
  })
}
