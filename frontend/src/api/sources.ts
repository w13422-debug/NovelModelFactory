import { mf1Request, type Mf1SourceWork } from './projects'
import type { Mf1CandidateSummary, Mf1EvidenceAnchor } from './candidates'

export type Mf1SourceFormat = 'txt' | 'epub'
export type Mf1NodeKind = 'volume' | 'chapter'
export type Mf1NodeConfidence = 'confirmed' | 'uncertain'
export type Mf1SourceNodeUpdate =
  | { title: string; confidence?: Mf1NodeConfidence }
  | { title?: string; confidence: Mf1NodeConfidence }
/** Durable server states for an import issue. Only accepted/dismissed are user actions. */
export type Mf1IssueDecision = 'open' | 'accepted' | 'dismissed'

export interface Mf1SourceInput {
  path: string
  title: string
  author: string
  source_format?: Mf1SourceFormat
}

export interface Mf1SourceNode {
  id: string
  document_id: string
  kind: Mf1NodeKind
  ordinal: number
  title: string
  char_start: number
  char_end: number
  body_start: number
  body_end: number
  parent_id: string | null
  confidence: Mf1NodeConfidence
  locator: Record<string, unknown>
  revision?: number
}

export interface Mf1SourceParagraph {
  id: string
  document_id: string
  node_id: string
  ordinal: number
  text: string
  char_start: number
  char_end: number
  locator: Record<string, unknown>
}

export interface Mf1SourceIssue {
  id: string
  code: string
  severity: 'block' | 'warn' | 'info'
  message: string
  char_start?: number | null
  char_end?: number | null
  decision?: Mf1IssueDecision | null
  revision?: number
}

export interface Mf1SourceTree {
  document?: {
    id: string
    title: string
    author: string
    source_format: Mf1SourceFormat
  }
  document_id?: string
  nodes: Mf1SourceNode[]
  paragraphs?: Mf1SourceParagraph[]
  chunks?: Mf1SourceChunk[]
  issues?: Mf1SourceIssue[]
  revision?: number
}

export interface Mf1SourceChunk {
  id: string
  document_id: string
  node_id: string
  chunk_plan_id: string
  ordinal: number
  char_start: number
  char_end: number
  source_slice_sha256: string
  paragraph_ids: string[]
}

export interface Mf1ParagraphCandidateLink {
  candidate: Mf1CandidateSummary
  binding: Mf1EvidenceAnchor
}

export interface Mf1SourceImport {
  id: string
  project_id: string
  request_key: string
  state: 'preflight' | 'committed' | 'discarded' | string
  title?: string
  author?: string
  document_id?: string | null
  committed_document_id?: string | null
  committed_work_id?: string | null
  document?: {
    id: string
    title: string
    author: string
    source_format: Mf1SourceFormat
    raw_sha256?: string
    canonical_sha256?: string
  }
  work?: Mf1SourceWork
  nodes?: Mf1SourceNode[]
  issues?: Mf1SourceIssue[]
  revision?: number
}

export interface Mf1PreflightInput extends Mf1SourceInput {
  request_key: string
}

function projectPath(projectId: string): string {
  return '/api/v1/projects/' + encodeURIComponent(projectId)
}

function unwrap<T>(data: { import: T } | { tree: T } | { node: T } | { issue: T } | T): T {
  if (typeof data === 'object' && data !== null) {
    if ('import' in data) return data.import
    if ('tree' in data) return data.tree
    if ('node' in data) return data.node
    if ('issue' in data) return data.issue
  }
  return data as T
}

export function createSourcePreflight(projectId: string, input: Mf1PreflightInput): Promise<Mf1SourceImport> {
  return mf1Request<{ import: Mf1SourceImport } | Mf1SourceImport>(
    projectPath(projectId) + '/sources/preflight',
    { method: 'POST', body: JSON.stringify(input) },
  ).then(unwrap)
}

export function fetchSourceImport(importId: string): Promise<Mf1SourceImport> {
  return mf1Request<{ import: Mf1SourceImport } | Mf1SourceImport>(
    '/api/v1/source-imports/' + encodeURIComponent(importId),
  ).then(unwrap)
}

export function fetchSourceImportTree(importId: string): Promise<Mf1SourceTree> {
  return mf1Request<Mf1SourceTree>(
    '/api/v1/source-imports/' + encodeURIComponent(importId) + '/tree',
  ).then(unwrap)
}

export function updateSourceNode(
  importId: string,
  nodeId: string,
  expectedRevision: number,
  editable: Mf1SourceNodeUpdate,
): Promise<Mf1SourceImport> {
  return mf1Request<{ import: Mf1SourceImport }>(
    '/api/v1/source-imports/' + encodeURIComponent(importId) + '/nodes/' + encodeURIComponent(nodeId),
    { method: 'PATCH', body: JSON.stringify({ expected_revision: expectedRevision, ...editable }) },
  ).then(unwrap)
}

export function decideSourceIssue(
  importId: string,
  issueId: string,
  expectedRevision: number,
  decision: Exclude<Mf1IssueDecision, 'open'>,
): Promise<Mf1SourceImport> {
  return mf1Request<{ import: Mf1SourceImport }>(
    '/api/v1/source-imports/' + encodeURIComponent(importId) + '/issues/' + encodeURIComponent(issueId) + '/decision',
    { method: 'POST', body: JSON.stringify({ expected_revision: expectedRevision, decision }) },
  ).then(unwrap)
}

export function commitSourceImport(importId: string, expectedRevision: number): Promise<Mf1SourceImport> {
  return mf1Request<{ import: Mf1SourceImport }>(
    '/api/v1/source-imports/' + encodeURIComponent(importId) + '/commit',
    { method: 'POST', body: JSON.stringify({ expected_revision: expectedRevision }) },
  ).then(unwrap)
}

export function discardSourceImport(importId: string, expectedRevision: number): Promise<Mf1SourceImport> {
  return mf1Request<{ import: Mf1SourceImport }>(
    '/api/v1/source-imports/' + encodeURIComponent(importId) + '/discard',
    { method: 'POST', body: JSON.stringify({ expected_revision: expectedRevision }) },
  ).then(unwrap)
}

export function fetchSourceTree(documentId: string): Promise<Mf1SourceTree> {
  return mf1Request<Mf1SourceTree>(
    '/api/v1/sources/' + encodeURIComponent(documentId) + '/tree',
  ).then(unwrap)
}

export function fetchSourceParagraph(paragraphId: string): Promise<Mf1SourceParagraph> {
  return mf1Request<{ paragraph: Mf1SourceParagraph }>(
    '/api/v1/source-paragraphs/' + encodeURIComponent(paragraphId),
  ).then((data) => data.paragraph)
}

export function fetchParagraphCandidateLinks(
  paragraphId: string,
  includeHistory = false,
): Promise<Mf1ParagraphCandidateLink[]> {
  const suffix = includeHistory ? '?include_history=true' : ''
  return mf1Request<{ links: Mf1ParagraphCandidateLink[] }>(
    '/api/v1/source-paragraphs/' + encodeURIComponent(paragraphId) + '/candidate-bindings' + suffix,
  ).then((data) => data.links)
}
