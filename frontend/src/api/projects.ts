export interface Mf1ApiProblem {
  code?: string
  message?: string
  details?: unknown
  request_id?: string
}

interface Mf1ApiEnvelope<T> {
  ok: boolean
  data?: T
  error?: Mf1ApiProblem
}

export class Mf1ApiError extends Error {
  readonly status: number
  readonly code: string
  readonly details: unknown
  readonly requestId: string | null

  constructor(status: number, problem?: Mf1ApiProblem) {
    super(problem?.message ?? `本地服务返回 HTTP ${status}`)
    this.name = 'Mf1ApiError'
    this.status = status
    this.code = problem?.code ?? 'unknown_error'
    this.details = problem?.details
    this.requestId = problem?.request_id ?? null
  }
}

export interface Mf1Project {
  id: string
  name: string
  root_relpath: string
  mode: 'book_atom_extraction'
  language: 'zh-CN'
  revision: number
  created_at: string
}

export interface Mf1SourceWork {
  id: string
  project_id: string
  title: string
  author: string
  identity_key: string
  status: string
  created_at: string
  document_id?: string | null
  source_format?: 'txt' | 'epub' | null
  canonical_sha256?: string | null
  /**
   * Authoritative documents belonging to this work. A work remains the only
   * partitioning unit; documents are independently selectable evidence views.
   * The scalar fields above are retained for servers that have not yet exposed
   * this projection.
   */
  documents?: Mf1SourceDocument[]
}

export interface Mf1SourceDocument {
  /** Current multi-document projection uses id; document_id is tolerated for transition payloads. */
  id?: string
  document_id?: string
  title?: string
  source_format?: 'txt' | 'epub' | null
  canonical_sha256?: string | null
}

export async function mf1Request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: {
      Accept: 'application/json',
      ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
      ...init?.headers,
    },
  })
  const raw = await response.text()
  let envelope: Mf1ApiEnvelope<T>
  try {
    envelope = JSON.parse(raw) as Mf1ApiEnvelope<T>
  } catch {
    throw new Mf1ApiError(response.status, { message: '本地服务返回了无法解析的响应' })
  }
  if (!response.ok || !envelope.ok) throw new Mf1ApiError(response.status, envelope.error)
  if (envelope.data === undefined) {
    throw new Mf1ApiError(response.status, {
      code: 'malformed_success_envelope',
      message: '本地服务成功响应缺少数据',
    })
  }
  return envelope.data
}

export async function fetchProjects(): Promise<Mf1Project[]> {
  const data = await mf1Request<{ projects: Mf1Project[] }>('/api/v1/projects')
  return data.projects
}

export async function createProject(name: string): Promise<Mf1Project> {
  const data = await mf1Request<{ project: Mf1Project }>('/api/v1/projects', {
    method: 'POST',
    body: JSON.stringify({ name }),
  })
  return data.project
}

export async function fetchProjectSources(projectId: string): Promise<Mf1SourceWork[]> {
  const data = await mf1Request<{ works: Mf1SourceWork[] }>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/sources`,
  )
  return data.works
}
