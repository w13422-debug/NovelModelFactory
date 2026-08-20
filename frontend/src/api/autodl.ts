export type AutoDLAuthKind = 'password' | 'private_key'

export interface ParsedSshCommand {
  host: string
  port: number
  username: string
  identity_file: string | null
}

export interface AutoDLProfile {
  id: string
  name: string
  host: string
  port: number
  username: string
  auth_kind: AutoDLAuthKind
  has_credential: boolean
  identity_file: string | null
  known_hosts_relpath: string
  hostkey_algorithm: string | null
  hostkey_sha256: string | null
  hostkey_confirmed_at: string | null
  instance_marker: string | null
  enabled: boolean
  revision: number
  created_at: string
  updated_at: string
}

export interface AutoDLHostKeyProbe {
  endpoint: string
  algorithm: string
  fingerprint: string
  state: 'confirmation_required' | 'trusted'
  confirmation_required: boolean
  profile?: AutoDLProfile
}

export interface AutoDLPreflight {
  id: string
  profile_id: string
  phase: 'host' | 'training'
  attempt_no: number
  request_id: string
  run_id: string
  input_fingerprint: string
  state: 'queued' | 'staging' | 'running' | 'succeeded' | 'failed' | 'remote_unknown'
  remote_task_id: string
  queue_seq: number
  queue_position: number | null
  queue_head_id: string | null
  is_queue_head: boolean
  active_task_id: string | null
  claimable: boolean
  runner_sha256: string
  toolchain_lock_sha256: string
  remote_relpath: string
  receipt_relpath: string | null
  receipt_sha256: string | null
  exit_code: number | null
  error_code: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  idempotent_replay?: boolean
}

export type AutoDLRemoteTaskState =
  | 'queued'
  | 'submitting'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'remote_unknown'

export interface AutoDLRemoteTask {
  id: string
  profile_id: string
  phase:
    | 'host_preflight'
    | 'training_preflight'
    | 'bootstrap_toolchain'
    | 'mf0_base_inference'
    | 'acquire_base_model'
    | 'prepare_base_gguf'
    | 'train_qlora'
    | 'merge_lora'
    | 'convert_gguf'
    | 'quantize_gguf'
    | 'gguf_smoke'
  attempt_no: number
  request_id: string
  run_id: string
  input_fingerprint: string
  state: AutoDLRemoteTaskState
  queue_seq: number
  queue_position: number | null
  queue_head_id: string | null
  is_queue_head: boolean
  active_task_id: string | null
  claimable: boolean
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

interface Envelope<T> {
  ok: boolean
  data?: T
  error?: { code?: string; message?: string; request_id?: string }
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
  let envelope: Envelope<T>
  try {
    envelope = JSON.parse(raw) as Envelope<T>
  } catch {
    throw new Error(`本地服务返回 HTTP ${response.status}，且响应无法解析`)
  }
  if (!response.ok || !envelope.ok || envelope.data === undefined) {
    const requestId = envelope.error?.request_id ? `（${envelope.error.request_id}）` : ''
    throw new Error(`${envelope.error?.message ?? `本地服务返回 HTTP ${response.status}`}${requestId}`)
  }
  return envelope.data
}

function postJson<T>(path: string, body: unknown): Promise<T> {
  return requestJson<T>(path, { method: 'POST', body: JSON.stringify(body) })
}

export function parseAutoDLSshCommand(command: string): Promise<ParsedSshCommand> {
  return postJson('/api/v1/autodl/profiles/parse-ssh', { command })
}

export function fetchAutoDLProfiles(): Promise<AutoDLProfile[]> {
  return requestJson<{ profiles: AutoDLProfile[] }>('/api/v1/autodl/profiles').then(
    ({ profiles }) => profiles,
  )
}

export function createAutoDLProfile(input: {
  name: string
  host: string
  port: number
  username: string
  auth_kind: AutoDLAuthKind
  identity_file: string | null
  secret: string | null
}): Promise<AutoDLProfile> {
  return postJson('/api/v1/autodl/profiles', input)
}

export function probeAutoDLHostKey(profileId: string): Promise<AutoDLHostKeyProbe> {
  return postJson(`/api/v1/autodl/profiles/${encodeURIComponent(profileId)}/probe-host-key`, {})
}

export function confirmAutoDLHostKey(
  profileId: string,
  probe: Pick<AutoDLHostKeyProbe, 'algorithm' | 'fingerprint'>,
): Promise<AutoDLHostKeyProbe> {
  return postJson(`/api/v1/autodl/profiles/${encodeURIComponent(profileId)}/probe-host-key`, {
    confirmation: 'confirm-exact-host-key',
    expected_algorithm: probe.algorithm,
    expected_fingerprint: probe.fingerprint,
  })
}

export function startAutoDLPreflight(
  profileId: string,
  phase: 'host' | 'training',
): Promise<AutoDLPreflight> {
  return postJson(`/api/v1/autodl/profiles/${encodeURIComponent(profileId)}/preflight`, { phase })
}

export function fetchAutoDLPreflights(profileId?: string): Promise<AutoDLPreflight[]> {
  const query = profileId ? `?profile_id=${encodeURIComponent(profileId)}` : ''
  return requestJson<{ preflights: AutoDLPreflight[] }>(`/api/v1/autodl/preflights${query}`).then(
    ({ preflights }) => preflights,
  )
}

export function startToolchainBootstrap(
  profileId: string,
  requestId?: string,
): Promise<AutoDLRemoteTask> {
  return postJson(`/api/v1/autodl/profiles/${encodeURIComponent(profileId)}/toolchain-bootstrap`, {
    ...(requestId ? { request_id: requestId } : {}),
  })
}

export function fetchRemoteTasks(profileId?: string): Promise<AutoDLRemoteTask[]> {
  const query = profileId ? `?profile_id=${encodeURIComponent(profileId)}` : ''
  return requestJson<{ remote_tasks: AutoDLRemoteTask[] }>(
    `/api/v1/autodl/remote-tasks${query}`,
  ).then(({ remote_tasks }) => remote_tasks)
}

export function fetchRemoteTask(taskId: string): Promise<AutoDLRemoteTask> {
  return requestJson(`/api/v1/autodl/remote-tasks/${encodeURIComponent(taskId)}`)
}
