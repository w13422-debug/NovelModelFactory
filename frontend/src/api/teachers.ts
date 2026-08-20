import { mf1Request } from './projects'

export type Mf3ProviderKind = 'openai' | 'deepseek' | 'openai_compatible' | 'ollama'
export type Mf3Deployment = 'local' | 'remote' | 'autodl'
export type Mf3TeacherRole =
  | 'candidate_generator'
  | 'quote_verifier'
  | 'classification_reviewer'
  | 'difficult_sample_generator'
  | 'final_judge'
export type Mf3BatchPurpose = 'train_candidate' | 'validation_candidate'
export type Mf3BatchState =
  | 'draft'
  | 'frozen'
  | 'running'
  | 'paused'
  | 'completed'
  | 'completed_with_errors'
  | 'budget_exhausted'
  | 'cancelled'
  | 'failed'
export type Mf3BatchAction = 'freeze' | 'start' | 'pause' | 'resume' | 'cancel'
export type Mf3Risk = 'low' | 'medium' | 'high'
export type Mf3CrossReviewState =
  | 'awaiting_primary'
  | 'deterministic_checked'
  | 'awaiting_quote_review'
  | 'awaiting_classification_review'
  | 'awaiting_judge'
  | 'risk_scored'
  | 'ready_for_human'
  | 'cancelled'
  | 'failed'
export type Mf3ReviewVerdict =
  | 'agree'
  | 'disagree'
  | 'uncertain'
  | 'support_primary'
  | 'support_suggestion'
  | 'needs_human'

export interface Mf3ProviderProfile {
  id: string
  name: string
  kind: Mf3ProviderKind
  deployment: Mf3Deployment
  base_url: string
  config: Record<string, unknown>
  has_credential: boolean
  enabled: number | boolean
  revision: number
  created_at: string
  updated_at: string
}

export interface Mf3ProviderInput {
  name: string
  kind: Mf3ProviderKind
  deployment: Mf3Deployment
  base_url?: string
  api_key?: string
}

export interface Mf3ModelSnapshot {
  id: string
  provider_profile_id: string
  provider_revision: number
  resolved_base_url: string
  models: string[]
  models_sha256: string
  raw_asset_relpath: string
  raw_sha256: string
  raw_byte_count: number
  discovered_at: string
  created_at: string
}

export interface Mf3TeacherProfile {
  id: string
  provider_profile_id: string
  model_snapshot_id: string
  requested_model: string
  resolved_model: string
  model_revision: string
  model_family: string
  params: {
    temperature: number
    max_output_tokens: number
    response_format?: string
  }
  params_sha256: string
  probe_receipt_sha256?: string | null
  enabled: number | boolean
  revision: number
  created_at: string
}

export interface Mf3TeacherInput {
  provider_profile_id: string
  model_snapshot_id: string
  requested_model: string
  model_revision?: string
  model_family: string
  temperature: number
  max_output_tokens: number
}

export interface Mf3RoleBinding {
  id: string
  batch_id: string
  teacher_profile_id: string
  role: Mf3TeacherRole
  prompt_id: string
  prompt_sha256: string
  ordinal: number
  required: number | boolean
  created_at: string
}

export interface Mf3BudgetSummary {
  calls: number
  input_tokens: number
  output_tokens: number
  cost_micros: number
}

export interface Mf3DistillationWorkItem {
  batch_id: string
  chunk_id: string
  generator_role_binding_id: string
  ordinal: number
  source_sha256: string
  chunk_plan_sha256: string
  created_at: string
}

export interface Mf3DistillationAttempt {
  id: string
  batch_id: string
  role_binding_id: string
  teacher_profile_id: string
  chunk_id: string
  attempt_no: number
  retry_of_attempt_id?: string | null
  request_id: string
  state: 'queued' | 'reserved' | 'running' | 'succeeded' | 'failed' | 'outcome_unknown' | 'cancelled'
  parse_status: 'not_run' | 'passed' | 'failed'
  validation_status: 'not_run' | 'passed' | 'failed'
  failure_stage?: string | null
  error_code?: string | null
  provider_request_id?: string | null
  request_sha256: string
  raw_sha256?: string | null
  parsed_sha256?: string | null
  filtered_sha256?: string | null
  resolved_model: string
  model_revision: string
  source_sha256: string
  chunk_plan_sha256: string
  prompt_sha256: string
  schema_sha256: string
  params_sha256: string
  input_tokens?: number | null
  output_tokens?: number | null
  cost_micros?: number | null
  cost_currency?: string | null
  latency_ms?: number | null
  atom_attempt_id?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
}

export interface Mf3ValidatorReceipt {
  id: string
  attempt_id: string
  validator: string
  version: string
  input_sha256: string
  result: 'passed' | 'failed'
  report_asset_relpath: string
  report_sha256: string
  report_byte_count: number
  created_at: string
}

export interface Mf3CrossReviewReceipt {
  id: string
  unit_id: string
  reviewer_attempt_id: string
  role: Extract<Mf3TeacherRole, 'quote_verifier' | 'classification_reviewer' | 'final_judge'>
  verdict: Mf3ReviewVerdict
  dimensions: Record<string, unknown>
  rationale_asset_relpath: string
  rationale_sha256: string
  rationale_byte_count: number
  suggested_candidate_id?: string | null
  created_at: string
}

export interface Mf3ReviewCandidateSummary {
  id: string
  title?: string
  atom_kind?: string
  binding_status?: 'exact_unique' | 'exact_ambiguous' | 'not_found' | 'manual'
  review_state?: 'pending' | 'accepted' | 'rejected'
  is_current?: boolean
}

export interface Mf3CrossReviewUnit {
  id: string
  batch_id: string
  target_candidate_id: string
  state: Mf3CrossReviewState
  risk: Mf3Risk | null
  risk_reasons: string[]
  policy_sha256: string
  revision: number
  created_at: string
  failure_stage?: string | null
  candidate: Mf3ReviewCandidateSummary
  validator_receipts: Mf3ValidatorReceipt[]
  review_receipts: Mf3CrossReviewReceipt[]
  reviewer_attempts: Mf3DistillationAttempt[]
}

export interface Mf3ReviewQueueSummary {
  total: number
  low: number
  medium: number
  high: number
  ready_for_human: number
  failed: number
  pending: number
}

export interface Mf3ReviewQueue {
  items: Mf3CrossReviewUnit[]
  summary: Mf3ReviewQueueSummary
}

export interface Mf3ReviewQueueFilters {
  risk?: Mf3Risk
  state?: Mf3CrossReviewState
  disagreement?: boolean
}

export interface Mf3DistillationBatch {
  id: string
  project_id: string
  partition_plan_id: string
  purpose: Mf3BatchPurpose
  dataset_scope_sha256: string
  prompt_bundle_sha256: string
  schema_sha256: string
  policy_sha256: string
  validator_bundle_sha256: string
  max_calls: number
  max_input_tokens: number
  max_output_tokens: number
  max_cost_micros: number
  budget_currency: string
  pricing: {
    currency: string
    input_cost_micros_per_million: number
    output_cost_micros_per_million: number
  }
  pricing_snapshot_sha256: string
  max_attempts_per_cell: number
  state: Mf3BatchState
  revision: number
  role_bindings: Mf3RoleBinding[]
  worklist: Mf3DistillationWorkItem[]
  attempts: Mf3DistillationAttempt[]
  budget: Mf3BudgetSummary
  created_at: string
  updated_at: string
}

export interface Mf3BatchInput {
  partition_plan_id: string
  purpose: Mf3BatchPurpose
  max_calls: number
  max_input_tokens: number
  max_output_tokens: number
  max_cost_micros: number
  budget_currency: string
  input_cost_micros_per_million: number
  output_cost_micros_per_million: number
  max_attempts_per_cell: number
}

export async function createTeacherProvider(input: Mf3ProviderInput): Promise<Mf3ProviderProfile> {
  const data = await mf1Request<{ provider: Mf3ProviderProfile }>('/api/v1/teacher-providers', {
    method: 'POST',
    body: JSON.stringify(input),
  })
  return data.provider
}

export async function fetchTeacherProviders(): Promise<Mf3ProviderProfile[]> {
  const data = await mf1Request<{ providers: Mf3ProviderProfile[] }>('/api/v1/teacher-providers')
  return data.providers
}

export async function discoverTeacherModels(
  providerId: string,
  transientApiKey?: string,
): Promise<Mf3ModelSnapshot> {
  const data = await mf1Request<{ snapshot: Mf3ModelSnapshot }>(
    `/api/v1/teacher-providers/${encodeURIComponent(providerId)}/models/discover`,
    {
      method: 'POST',
      body: JSON.stringify(transientApiKey ? { api_key: transientApiKey } : {}),
    },
  )
  return data.snapshot
}

export async function createTeacherProfile(input: Mf3TeacherInput): Promise<Mf3TeacherProfile> {
  const data = await mf1Request<{ teacher: Mf3TeacherProfile }>('/api/v1/teacher-profiles', {
    method: 'POST',
    body: JSON.stringify(input),
  })
  return data.teacher
}

export async function fetchTeacherProfiles(): Promise<Mf3TeacherProfile[]> {
  const data = await mf1Request<{ teachers: Mf3TeacherProfile[] }>('/api/v1/teacher-profiles')
  return data.teachers
}

export async function createDistillationBatch(
  projectId: string,
  input: Mf3BatchInput,
): Promise<Mf3DistillationBatch> {
  const data = await mf1Request<{ batch: Mf3DistillationBatch }>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/distillation-batches`,
    { method: 'POST', body: JSON.stringify(input) },
  )
  return data.batch
}

export async function fetchDistillationBatches(projectId: string): Promise<Mf3DistillationBatch[]> {
  const data = await mf1Request<{ batches: Mf3DistillationBatch[] }>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/distillation-batches`,
  )
  return data.batches
}

export async function fetchDistillationBatch(batchId: string): Promise<Mf3DistillationBatch> {
  const data = await mf1Request<{ batch: Mf3DistillationBatch }>(
    `/api/v1/distillation-batches/${encodeURIComponent(batchId)}`,
  )
  return data.batch
}

export async function addTeacherRoleBinding(
  batchId: string,
  input: { teacher_profile_id: string; role: Mf3TeacherRole; ordinal?: number; required?: boolean },
): Promise<Mf3RoleBinding> {
  const data = await mf1Request<{ role_binding: Mf3RoleBinding }>(
    `/api/v1/distillation-batches/${encodeURIComponent(batchId)}/role-bindings`,
    { method: 'POST', body: JSON.stringify(input) },
  )
  return data.role_binding
}

export async function transitionDistillationBatch(
  batchId: string,
  expectedRevision: number,
  action: Mf3BatchAction,
): Promise<Mf3DistillationBatch> {
  const confirmation = action === 'freeze'
    ? 'freeze-distillation-batch'
    : action === 'cancel'
      ? 'cancel-distillation-batch'
      : ''
  const data = await mf1Request<{ batch: Mf3DistillationBatch }>(
    `/api/v1/distillation-batches/${encodeURIComponent(batchId)}/transition`,
    {
      method: 'POST',
      body: JSON.stringify({ expected_revision: expectedRevision, action, confirmation }),
    },
  )
  return data.batch
}

export async function generateDistillationChunk(
  batchId: string,
  input: { chunk_id: string; role_binding_id: string; request_id?: string },
): Promise<Mf3DistillationAttempt> {
  const data = await mf1Request<{ attempt: Mf3DistillationAttempt }>(
    `/api/v1/distillation-batches/${encodeURIComponent(batchId)}/generate`,
    { method: 'POST', body: JSON.stringify(input) },
  )
  return data.attempt
}

export async function fetchDistillationAttempt(attemptId: string): Promise<Mf3DistillationAttempt> {
  const data = await mf1Request<{ attempt: Mf3DistillationAttempt }>(
    `/api/v1/distillation-attempts/${encodeURIComponent(attemptId)}`,
  )
  return data.attempt
}

export async function confirmDistillationAttemptFailed(
  attemptId: string,
  reason: string,
): Promise<Mf3DistillationAttempt> {
  const data = await mf1Request<{ attempt: Mf3DistillationAttempt }>(
    `/api/v1/distillation-attempts/${encodeURIComponent(attemptId)}/resolve-outcome`,
    {
      method: 'POST',
      body: JSON.stringify({ decision: 'confirmed_failed', reason }),
    },
  )
  return data.attempt
}

export async function fetchAtomAttemptCandidateIds(atomAttemptId: string): Promise<string[]> {
  const data = await mf1Request<{ attempt: { candidates?: Array<{ id: string }> } }>(
    `/api/v1/candidate-attempts/${encodeURIComponent(atomAttemptId)}`,
  )
  return (data.attempt.candidates ?? []).map((candidate) => candidate.id).filter(Boolean)
}

export async function fetchReviewQueue(
  batchId: string,
  filters: Mf3ReviewQueueFilters = {},
): Promise<Mf3ReviewQueue> {
  const query = new URLSearchParams()
  if (filters.risk) query.set('risk', filters.risk)
  if (filters.state) query.set('state', filters.state)
  if (filters.disagreement !== undefined) query.set('disagreement', String(filters.disagreement))
  const suffix = query.size ? `?${query.toString()}` : ''
  return mf1Request<Mf3ReviewQueue>(
    `/api/v1/distillation-batches/${encodeURIComponent(batchId)}/review-queue${suffix}`,
  )
}

export async function fetchCrossReviewUnit(unitId: string): Promise<Mf3CrossReviewUnit> {
  const data = await mf1Request<{ unit: Mf3CrossReviewUnit }>(
    `/api/v1/cross-review-units/${encodeURIComponent(unitId)}`,
  )
  return data.unit
}

export async function runCrossReview(
  batchId: string,
  input: { candidate_id: string; request_id?: string },
): Promise<Mf3CrossReviewUnit> {
  const data = await mf1Request<{ unit: Mf3CrossReviewUnit }>(
    `/api/v1/distillation-batches/${encodeURIComponent(batchId)}/cross-reviews`,
    { method: 'POST', body: JSON.stringify(input) },
  )
  return data.unit
}

export async function retryCrossReviewUnit(
  unitId: string,
  input: { request_id?: string } = {},
): Promise<Mf3CrossReviewUnit> {
  const data = await mf1Request<{ unit: Mf3CrossReviewUnit }>(
    `/api/v1/cross-review-units/${encodeURIComponent(unitId)}/retry`,
    { method: 'POST', body: JSON.stringify(input) },
  )
  return data.unit
}

export async function reconcileDistillationBatch(batchId: string): Promise<Mf3DistillationBatch> {
  const data = await mf1Request<{ batch: Mf3DistillationBatch }>(
    `/api/v1/distillation-batches/${encodeURIComponent(batchId)}/reconcile`,
    { method: 'POST', body: JSON.stringify({}) },
  )
  return data.batch
}
