export interface SystemStatus {
  status: 'ok'
  product: string
  version: string
  schemaVersion: string
  language: 'zh-CN'
  capability: 'book_atom_extraction'
  stage: string
}

export interface Mf0Candidate {
  id: string
  role: 'baseline_default' | 'one_time_challenger'
  repository: string
  revision: string
  thinking: string
}

export interface Mf0Plan {
  stage: 'MF-0F'
  status: 'preparing_real_validation'
  language: 'zh-CN'
  capability: 'book_atom_extraction'
  default_candidate_id: string
  challenger_candidate_id: string
  candidates: Mf0Candidate[]
  selection_policy: {
    policy_id: string
    state: 'preregistered'
    raw_output_contract: 'book-atom-candidate/v1'
    minimum_works: number
    minimum_chunks: number
    maximum_chunks: number
    training_eligibility: 'never'
  }
  gold_policy: {
    state: 'preregistered'
    record_contract: 'book-atom-candidate/v1'
    authority_kind: 'human_local'
    binder_version: 'mf0-selection-gold-binder/v1'
    training_eligibility: 'never'
  }
  contract_hashes: Record<string, string>
}

export interface Mf0SelectionSourceInput {
  path: string
  title: string
  author: string
}

export interface Mf0SelectionGeneration {
  generation_id: string
  state: 'frozen'
  partition: 'model_selection'
  training_eligibility: 'never'
  work_count: number
  chunk_count: number
  root_sha256: string
  contract_status: 'current' | 'superseded'
  manifest_path: string
}

export interface Mf0SelectionPreparationResult extends Mf0SelectionGeneration {
  schema: 'model-factory-mf0-selection-validation/v1'
  status: 'pass'
  member_count: number
  forbidden_uses: ['train', 'validation', 'evaluation_test', 'few_shot']
}

interface HealthEnvelope {
  ok: boolean
  data?: {
    status?: string
    product?: string
    version?: string
    schema_version?: string
    language?: string
    capability?: string
  }
}

interface VersionEnvelope {
  ok: boolean
  data?: { stage?: string }
}

interface Mf0PlanEnvelope {
  ok: boolean
  data?: Mf0Plan
}

interface Mf0SelectionGenerationsEnvelope {
  ok: boolean
  data?: { generations?: Mf0SelectionGeneration[] }
}

interface Mf0SelectionPreparationEnvelope {
  ok: boolean
  data?: Mf0SelectionPreparationResult
  error?: { message?: string }
}

async function readJson<T>(path: string): Promise<T> {
  const response = await fetch(path, { headers: { Accept: 'application/json' } })
  if (!response.ok) throw new Error(`本地服务返回 HTTP ${response.status}`)
  return response.json() as Promise<T>
}

async function postJson<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(path, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  const raw = await response.text()
  let payload: T & { error?: { message?: string } }
  try {
    payload = JSON.parse(raw) as T & { error?: { message?: string } }
  } catch {
    if (!response.ok) throw new Error(`本地服务返回 HTTP ${response.status}`)
    throw new Error('本地服务返回了无法解析的响应')
  }
  if (!response.ok) {
    throw new Error(payload.error?.message ?? `本地服务返回 HTTP ${response.status}`)
  }
  return payload
}

export async function fetchSystemStatus(): Promise<SystemStatus> {
  const [health, version] = await Promise.all([
    readJson<HealthEnvelope>('/api/v1/health'),
    readJson<VersionEnvelope>('/api/v1/version'),
  ])
  const data = health.data
  if (
    !health.ok ||
    !version.ok ||
    data?.status !== 'ok' ||
    data.language !== 'zh-CN' ||
    data.capability !== 'book_atom_extraction'
  ) {
    throw new Error('本地服务能力契约不匹配')
  }
  return {
    status: 'ok',
    product: data.product ?? 'Novel Agent Model Factory',
    version: data.version ?? 'unknown',
    schemaVersion: data.schema_version ?? 'none',
    language: 'zh-CN',
    capability: 'book_atom_extraction',
    stage: version.data?.stage ?? 'unknown',
  }
}

export async function fetchMf0Plan(): Promise<Mf0Plan> {
  const envelope = await readJson<Mf0PlanEnvelope>('/api/v1/mf0/plan')
  const plan = envelope.data
  if (
    !envelope.ok ||
    plan?.stage !== 'MF-0F' ||
    plan.language !== 'zh-CN' ||
    plan.capability !== 'book_atom_extraction' ||
    plan.selection_policy.training_eligibility !== 'never' ||
    plan.selection_policy.raw_output_contract !== 'book-atom-candidate/v1' ||
    plan.gold_policy.record_contract !== 'book-atom-candidate/v1' ||
    plan.gold_policy.authority_kind !== 'human_local' ||
    plan.gold_policy.training_eligibility !== 'never' ||
    plan.candidates.length !== 2
  ) {
    throw new Error('MF-0F 真实模型验证契约不匹配')
  }
  return plan
}

export async function fetchMf0SelectionGenerations(): Promise<Mf0SelectionGeneration[]> {
  const envelope = await readJson<Mf0SelectionGenerationsEnvelope>(
    '/api/v1/mf0/selection/generations',
  )
  const generations = envelope.data?.generations
  if (!envelope.ok || !Array.isArray(generations)) {
    throw new Error('无法读取模型选型数据集列表')
  }
  return generations
}

export async function prepareMf0SelectionGeneration(input: {
  sources: Mf0SelectionSourceInput[]
  target_chunks: number
}): Promise<Mf0SelectionPreparationResult> {
  const envelope = await postJson<Mf0SelectionPreparationEnvelope>(
    '/api/v1/mf0/selection/generations',
    { ...input, confirmation: 'permanent-never-train' },
  )
  const result = envelope.data
  if (
    !envelope.ok ||
    result?.status !== 'pass' ||
    result.contract_status !== 'current' ||
    result.partition !== 'model_selection' ||
    result.training_eligibility !== 'never'
  ) {
    throw new Error(envelope.error?.message ?? '模型选型数据冻结失败')
  }
  return result
}
