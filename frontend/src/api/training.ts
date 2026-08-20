export type TrainingExperimentState =
  | 'draft'
  | 'frozen'
  | 'waiting_for_instance'
  | 'running_phase'
  | 'awaiting_user'
  | 'pipeline_failed'
  | 'pipeline_cancelled'
  | 'remote_succeeded'
  | 'downloading'
  | 'download_failed'
  | 'local_verified'
  | 'delivered'

export type TrainingRemoteTaskState =
  | 'queued'
  | 'submitting'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'remote_unknown'
  | 'resume_available'
  | 'interrupted'
  | 'remote_lost'
  | 'cancelling'
  | 'cancelled'

export type TrainingPhase =
  | 'acquire_base_model'
  | 'prepare_base_gguf'
  | 'train_qlora'
  | 'merge_lora'
  | 'convert_gguf'
  | 'quantize_gguf'
  | 'gguf_smoke'

export type TrainingExecutionMode = 'stepwise' | 'automatic'
export type TrainingArtifactState = 'remote_frozen' | 'local_verified'
export type TrainingTransferState = 'pending' | 'running' | 'failed' | 'succeeded'
export type LocalGgufSmokeState = 'succeeded' | 'failed'

export interface TrainingDatasetMember {
  ordinal: number
  sample_id: string
  work_id: string
  split: 'train' | 'validation'
  source_relpath: string
  asset_relpath: string
  record_sha256: string
}

export interface TrainingDataset {
  id: string
  state: 'frozen'
  manifest_relpath: string
  manifest_sha256: string
  root_sha256: string
  snapshot_relpath: string
  snapshot_sha256: string
  member_count: number
  members: TrainingDatasetMember[]
  created_at: string
}

export interface TrainingSpec {
  engine: 'llama_factory'
  finetuning_type: 'lora'
  quantization_bit: 4
  template: string
  cutoff_len: number
  learning_rate: string
  num_train_epochs: number
  per_device_train_batch_size: number
  gradient_accumulation_steps: number
  seed: number
  lora_rank: number
  lora_alpha: number
  lora_dropout: string
  target_modules: string[]
  warmup_ratio: string
  logging_steps: number
  save_steps: number
  save_total_limit: number
  bf16: boolean
  fp16: boolean
  gradient_checkpointing: boolean
  world_size: number
  deepspeed: string
}

export interface TrainingTemplate {
  id: 'quick_validation' | 'general' | 'high_quality_slow' | 'low_vram' | 'long_context'
  label: string
  description: string
  spec: TrainingSpec
}

export interface TrainingTemplateCatalog {
  schema: 'model-factory-mf5-training-template-catalog/v1'
  catalog_sha256: string
  templates: TrainingTemplate[]
}

export interface TrainingEstimate {
  schema: 'model-factory-mf5-training-estimate/v1'
  method: 'deterministic-conservative-v1'
  template_id: TrainingTemplate['id'] | null
  template_catalog_sha256: string
  estimate_sha256: string
  dataset: {
    id: string
    root_sha256: string
    member_count: number
    train_member_count: number
  }
  spec_sha256: string
  preflight: { id: string; receipt_sha256: string }
  available: { gpu_name: string; vram_bytes: number; workspace_free_bytes: number }
  estimated: {
    optimizer_steps: number
    token_work_upper_bound: number
    training_minutes: number
    peak_vram_bytes: number
    peak_disk_bytes: number
    cost: { status: 'unknown'; reason: string }
  }
  warnings: string[]
  ready: boolean
  disclaimer: string
}

export interface TrainingExperimentArtifact {
  relpath: string | null
  sha256: string | null
}

export interface TrainingExperiment {
  id: string
  state: TrainingExperimentState
  dataset: TrainingDataset
  profile_id: string
  selected_base: {
    study_id: string
    pair_id: string
    candidate_id: string
    repository: string
    revision: string
    report_sha256: string
    report_root_sha256: string
  }
  spec: TrainingSpec
  spec_sha256: string
  toolchain_lock_sha256: string
  created_at: string
  frozen_at: string | null
  template_id?: TrainingTemplate['id'] | null
  template_catalog_sha256?: string | null
  estimate?: TrainingEstimate | null
  artifacts?: Record<string, TrainingExperimentArtifact>
}

export interface TrainingReadinessGate<T = unknown> {
  ready: boolean
  value: T | null
}

export interface TrainingReadiness {
  selected_base: TrainingReadinessGate<TrainingExperiment['selected_base']>
  dataset: TrainingReadinessGate<TrainingDataset>
  profile: TrainingReadinessGate<unknown>
  preflight: TrainingReadinessGate<unknown>
  bootstrap: TrainingReadinessGate<unknown>
  ready: boolean
}

export interface TrainingPhaseAttempt {
  id: string
  experiment_id: string
  remote_task_id: string
  phase: TrainingPhase
  attempt_no: number
  resume_of_attempt_id: string | null
  input_fingerprint: string
  execution_mode: TrainingExecutionMode
  plan_relpath: string
  plan_sha256: string
  plan_root_sha256: string
  created_at: string
  task_state: TrainingRemoteTaskState
  error_code: string | null
  request_id: string
  started_at: string | null
  finished_at: string | null
}

export interface TrainingArtifact {
  id: string
  experiment_id: string
  phase_attempt_id: string | null
  kind: 'adapter' | 'merged_model' | 'gguf_f16' | 'gguf_q4_k_m' | 'report'
  format: string
  quantization: string | null
  role: 'base' | 'merged'
  remote_relpath: string
  local_relpath: string | null
  artifact_sha256: string
  size: number
  generation_no: number
  state: TrainingArtifactState
  created_at: string
}

export interface ArtifactTransfer {
  id: string
  artifact_id: string
  direction: 'download'
  attempt_no: number
  partial_relpath: string
  offset: number
  expected_sha256: string
  state: TrainingTransferState
  error_code: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export interface LocalGgufSmokeReceipt {
  id: string
  schema: string
  state: LocalGgufSmokeState
  experiment_id: string
  artifact_id: string
  artifact_role: 'merged_q4_k_m'
  attempt_no: number
  llama_cli_path: string
  llama_cli_sha256: string
  llama_cpp_revision: string
  model_sha256: string
  prompt: string
  prompt_sha256: string
  seed: number
  token_count: number
  command: string[]
  exit_code: number
  stdout_relpath: string
  stdout_sha256: string
  stderr_relpath: string
  stderr_sha256: string
  receipt_relpath: string
  receipt_sha256: string
  created_at: string
}

export interface TrainingRuntimeSummary {
  attempts: TrainingPhaseAttempt[]
  artifacts: TrainingArtifact[]
  transfers: ArtifactTransfer[]
  local_gguf_smokes: LocalGgufSmokeReceipt[]
}

export interface TrainingEvent {
  schema: 'nmf-training-event/v1'
  sequence: number
  emitted_at: string
  kind: 'lifecycle' | 'log' | 'checkpoint'
  phase: TrainingPhase
  stream: 'stdout' | 'stderr' | null
  level: 'info' | 'warning' | 'error'
  message: string
  step: number | null
  epoch: number | null
  loss: number | null
  peak_vram_bytes: number | null
  checkpoint_step: number | null
}

export interface TrainingEventProjection {
  schema: 'model-factory-mf5-training-event-projection/v1'
  task_id: string
  attempt_id: string
  available: boolean
  generation: number
  offset: number
  observed_size: number
  eof: boolean
  last_chunk_sha256: string | null
  projection: {
    latest_step: number | null
    latest_loss: number | null
    peak_vram_bytes: number | null
  }
  events: TrainingEvent[]
}

export interface TrainingRemoteTask {
  id: string
  profile_id: string
  phase: TrainingPhase
  attempt_no: number
  request_id: string
  run_id: string
  input_fingerprint: string
  state: TrainingRemoteTaskState
  queue_seq?: number
  queue_position?: number | null
  queue_head_id?: string | null
  is_queue_head?: boolean
  active_task_id?: string | null
  claimable?: boolean
  runner_sha256: string
  toolchain_lock_sha256: string
  remote_relpath: string
  submission_receipt_relpath: string | null
  submission_receipt_sha256: string | null
  phase_receipt_relpath: string | null
  phase_receipt_sha256: string | null
  error_code: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  idempotent_replay?: boolean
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

export class TrainingApiError extends Error {
  readonly status: number
  readonly code: string
  readonly details: unknown
  readonly requestId: string | null

  constructor(status: number, problem?: ApiProblem) {
    super(problem?.message ?? `本地服务返回 HTTP ${status}`)
    this.name = 'TrainingApiError'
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
    throw new TrainingApiError(response.status, {
      code: 'invalid_json_response',
      message: '本地服务返回了无法解析的响应',
    })
  }
  if (!response.ok || !envelope.ok) throw new TrainingApiError(response.status, envelope.error)
  if (envelope.data === undefined) {
    throw new TrainingApiError(response.status, {
      code: 'malformed_success_envelope',
      message: '本地服务成功响应缺少数据',
    })
  }
  return envelope.data
}

const ROOT = '/api/v1/mf0/qlora'

function postJson<T>(path: string, body: unknown): Promise<T> {
  return requestJson<T>(path, { method: 'POST', body: JSON.stringify(body) })
}

export function fetchTrainingReadiness(profileId: string): Promise<TrainingReadiness> {
  return requestJson(`${ROOT}/readiness?profile_id=${encodeURIComponent(profileId)}`)
}

export function fetchTrainingDatasets(): Promise<TrainingDataset[]> {
  return requestJson<{ datasets: TrainingDataset[] }>(`${ROOT}/datasets`).then(({ datasets }) => datasets)
}

export function fetchTrainingTemplates(): Promise<TrainingTemplateCatalog> {
  return requestJson(`${ROOT}/templates`)
}

export function estimateTraining(input: {
  dataset_id: string
  profile_id: string
  spec: TrainingSpec
  template_id?: TrainingTemplate['id'] | null
}): Promise<TrainingEstimate> {
  return postJson(`${ROOT}/estimates`, input)
}

export function createTrainingExperiment(input: {
  dataset_id: string
  profile_id: string
  spec: TrainingSpec
  template_id?: TrainingTemplate['id'] | null
}): Promise<TrainingExperiment> {
  return postJson(`${ROOT}/experiments`, {
    ...input,
    confirmation: 'create-training-experiment',
  })
}

export function fetchTrainingExperiments(): Promise<TrainingExperiment[]> {
  return requestJson<{ experiments: TrainingExperiment[] }>(`${ROOT}/experiments`).then(
    ({ experiments }) => experiments,
  )
}

export function fetchTrainingExperiment(experimentId: string): Promise<TrainingExperiment> {
  return requestJson(`${ROOT}/experiments/${encodeURIComponent(experimentId)}`)
}

export function freezeTrainingExperiment(experimentId: string): Promise<TrainingExperiment> {
  return postJson(`${ROOT}/experiments/${encodeURIComponent(experimentId)}/freeze`, {
    confirmation: 'freeze-training-experiment',
  })
}

export function fetchTrainingRuntime(experimentId: string): Promise<TrainingRuntimeSummary> {
  return requestJson(`${ROOT}/experiments/${encodeURIComponent(experimentId)}/runtime`)
}

export function submitTrainingPhase(
  experimentId: string,
  phase: TrainingPhase,
  input: {
    execution_mode: TrainingExecutionMode
    request_id?: string
    resume_of_attempt_id?: string
  },
): Promise<TrainingRemoteTask> {
  return postJson(
    `${ROOT}/experiments/${encodeURIComponent(experimentId)}/phases/${encodeURIComponent(phase)}/submit`,
    {
      ...input,
      confirmation: 'submit-frozen-training-phase',
    },
  )
}

export function fetchTrainingRemoteTask(taskId: string): Promise<TrainingRemoteTask> {
  return requestJson(`${ROOT}/remote-tasks/${encodeURIComponent(taskId)}`)
}

export function fetchTrainingRemoteTaskEvents(taskId: string): Promise<TrainingEventProjection> {
  return requestJson(`${ROOT}/remote-tasks/${encodeURIComponent(taskId)}/events`)
}

export function downloadTrainingArtifact(
  experimentId: string,
  artifactId: string,
): Promise<TrainingArtifact> {
  return postJson(
    `${ROOT}/experiments/${encodeURIComponent(experimentId)}/artifacts/${encodeURIComponent(artifactId)}/download`,
    { confirmation: 'download-frozen-training-artifact' },
  )
}

export function runLocalGgufSmoke(
  experimentId: string,
  input: { artifact_id: string; llama_cli_path: string },
): Promise<LocalGgufSmokeReceipt> {
  return postJson(`${ROOT}/experiments/${encodeURIComponent(experimentId)}/local-gguf-smoke`, {
    ...input,
    confirmation: 'run-local-gguf-smoke',
  })
}
