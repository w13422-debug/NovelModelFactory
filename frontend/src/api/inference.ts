export type Mf0InferenceRemoteState =
  | 'planned'
  | 'queued'
  | 'submitting'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'remote_unknown'

export type Mf0InferencePairState = 'planned' | 'running' | 'outputs_ready' | 'failed'

export interface Mf0InferenceCandidate {
  candidate_id: string
  repository: string
  revision: string
  thinking: string
}

export interface Mf0InferenceReadiness {
  selection: null | {
    generation_id: string
    root_sha256: string
    manifest_sha256: string
    chunk_count: number
    contract_status: string
  }
  gold: null | {
    gold_generation_id: string
    selection_generation_id: string
    root_sha256: string
    manifest_sha256: string
    record_count: number
    item_count: number
    state: string
  }
  profile_id: string
  gates: {
    selection_current: boolean
    selection_exact_200: boolean
    gold_frozen: boolean
    profile_enabled: boolean
    host_key_confirmed: boolean
    instance_bound: boolean
    toolchain_bootstrap_succeeded: boolean
    training_preflight_succeeded: boolean
  }
  ready: boolean
  candidates: Mf0InferenceCandidate[]
  caveat: string
}

export interface Mf0InferenceRun {
  plan_run_id: string
  candidate_id: string
  repository: string
  revision: string
  state: Mf0InferenceRemoteState
  remote_task_id: string | null
  completed_chunks: number
  total_chunks: number
  output_manifest_sha256: string | null
  error_code: string | null
  request_id: string | null
}

export interface Mf0InferencePair {
  id: string
  profile_id: string
  selection_generation_id: string
  gold_generation_id: string
  runtime_manifest_sha256: string
  state: Mf0InferencePairState
  two_real_outputs_ready: boolean
  created_at: string
  runs: Mf0InferenceRun[]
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

export class Mf0InferenceApiError extends Error {
  readonly status: number
  readonly code: string
  readonly details: unknown
  readonly requestId: string | null

  constructor(status: number, problem?: ApiProblem) {
    super(problem?.message ?? `本地服务返回 HTTP ${status}`)
    this.name = 'Mf0InferenceApiError'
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
    throw new Mf0InferenceApiError(response.status, {
      code: 'invalid_json_response',
      message: '本地服务返回了无法解析的响应',
    })
  }
  if (!response.ok || !envelope.ok) {
    throw new Mf0InferenceApiError(response.status, envelope.error)
  }
  if (envelope.data === undefined) {
    throw new Mf0InferenceApiError(response.status, {
      code: 'malformed_success_envelope',
      message: '本地服务成功响应缺少数据',
    })
  }
  return envelope.data
}

const PAIRS_PATH = '/api/v1/mf0/inference/pairs'

export function fetchInferenceReadiness(profileId: string): Promise<Mf0InferenceReadiness> {
  return requestJson<Mf0InferenceReadiness>(
    `/api/v1/mf0/inference/readiness?profile_id=${encodeURIComponent(profileId)}`,
  )
}

export function createInferencePair(input: {
  profile_id: string
  selection_generation_id: string
  gold_generation_id: string
}): Promise<Mf0InferencePair> {
  return requestJson<Mf0InferencePair>(PAIRS_PATH, {
    method: 'POST',
    body: JSON.stringify({
      ...input,
      confirmation: 'run-real-base-model-selection',
    }),
  })
}

export function fetchInferencePairs(): Promise<Mf0InferencePair[]> {
  return requestJson<{ pairs: Mf0InferencePair[] }>(PAIRS_PATH).then(({ pairs }) => pairs)
}

export function fetchInferencePair(pairId: string): Promise<Mf0InferencePair> {
  return requestJson<Mf0InferencePair>(`${PAIRS_PATH}/${encodeURIComponent(pairId)}`)
}

export function submitInferenceCandidate(
  pairId: string,
  candidateId: string,
  requestId?: string,
): Promise<Mf0InferencePair> {
  return requestJson<Mf0InferencePair>(
    `${PAIRS_PATH}/${encodeURIComponent(pairId)}/candidates/${encodeURIComponent(candidateId)}/submit`,
    {
      method: 'POST',
      body: JSON.stringify(requestId ? { request_id: requestId } : {}),
    },
  )
}
