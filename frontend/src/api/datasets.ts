import { mf1Request } from './projects'

export type Mf2RecordDecision = 'accepted' | 'rejected' | 'revoked'
export type Mf2Split = 'train' | 'validation'

export interface Mf2Reason {
  code: string
  message: string
  details: Record<string, unknown>
  record_id?: string
  work_id?: string
}

export interface Mf2RecordCandidate {
  id: string
  chunk_id: string
  title: string
  atom_kind: string
  binding_status: 'exact_unique' | 'exact_ambiguous' | 'not_found' | 'manual'
  review_state: 'pending' | 'accepted' | 'rejected'
  is_current: boolean
  [key: string]: unknown
}

export interface Mf2RecordDecisionReceipt {
  id: string
  decision: Mf2RecordDecision
  authority_kind: 'human_local'
  local_reviewer_ref: string
  reason: string
  created_at: string
}

export interface Mf2RecordLineageItem {
  id: string
  parent_revision_id: string | null
  revision_no: number
  review_state: 'pending' | 'accepted' | 'rejected'
  review_revision: number
  target_items_count: number
  target_asset_sha256: string
  created_at: string
}

export interface Mf2SampleRecord {
  id: string
  project_id: string
  document_id: string
  chunk_id: string
  root_id: string
  parent_revision_id: string | null
  revision_no: number
  target_asset_relpath: string
  target_asset_sha256: string
  target_asset_byte_count: number
  target_items_count: number
  review_state: 'pending' | 'accepted' | 'rejected'
  review_revision: number
  target: { schema: 'book-atom-candidate/v1'; items: Record<string, unknown>[] }
  candidate_ids: string[]
  candidates: Mf2RecordCandidate[]
  decisions: Mf2RecordDecisionReceipt[]
  is_current: boolean
  eligibility: { eligible: boolean; reasons: Mf2Reason[] }
  lineage?: Mf2RecordLineageItem[]
  created_at: string
}

export interface Mf2EligibilityRecord {
  record_id: string
  chunk_id: string
  work_id: string
  split: Mf2Split
  target_items_count: number
  review_state: 'pending' | 'accepted' | 'rejected'
  eligible: boolean
  reasons: Mf2Reason[]
}

export interface Mf2FindingDiagnostic {
  status: 'computed' | 'partial'
  findings: Array<Record<string, unknown>>
  note?: string
}

export interface Mf2DistributionDiagnostic {
  status: 'computed'
  record_count: number
  empty_sample_count: number
  difficult_sample_count: number
  risk: Record<string, number>
  atom_kind: Record<string, number>
}

export interface Mf2EligibilityDiagnostics {
  source_hash_duplicates: Mf2FindingDiagnostic
  work_identity_mapping: Mf2FindingDiagnostic
  alias_edition_mapping: Mf2FindingDiagnostic
  chinese_ngram_contamination: Mf2FindingDiagnostic & { ngram_length?: number }
  quote_chunk_overlap: Mf2FindingDiagnostic
  distributions: Mf2DistributionDiagnostic
  sealed_test_assignments: {
    status: 'computed'
    targets_included: false
    items: Array<{ work_id: string; identity_key: string; state: 'sealed_assignment_only' }>
  }
}

export interface Mf2Eligibility {
  schema: 'model-factory-mf2-eligibility/v1'
  project_id: string
  partition_plan_id: string
  partition_plan_root_sha256: string
  eligible: boolean
  blockers: Mf2Reason[]
  warnings: Mf2Reason[]
  records: Mf2EligibilityRecord[]
  diagnostics: Mf2EligibilityDiagnostics
}

export interface Mf2DatasetSplit {
  dataset_id: string
  work_id: string
  split: Mf2Split
  assignment_reason: string
}

export interface Mf2DatasetMember {
  dataset_id: string
  ordinal: number
  sample_id: string
  sample_record_id: string
  work_id: string
  chunk_id: string
  split: Mf2Split
  record_sha256: string
}

export interface Mf2StoredValidation {
  id: string
  dataset_id: string
  validator: string
  version: string
  result: 'passed' | 'failed'
  report_asset_relpath: string
  report_sha256: string
  created_at: string
}

export interface Mf2DatasetValidation {
  schema: 'model-factory-mf2-dataset-validation/v1'
  dataset_id: string
  result: 'passed' | 'failed'
  errors: Mf2Reason[]
  root_sha256: string
  manifest_sha256: string
  diagnostics: Mf2EligibilityDiagnostics
}

export interface Mf2TrainingDataset {
  id: string
  project_id: string
  partition_plan_id: string
  purpose: 'training'
  generation_no: number
  state: 'frozen'
  manifest_relpath: string
  manifest_sha256: string
  root_sha256: string
  validation_report_relpath: string
  validation_report_sha256: string
  member_count: number
  created_at: string
  frozen_at: string
  splits: Mf2DatasetSplit[]
  members: Mf2DatasetMember[]
  validations: Mf2StoredValidation[]
}

const projectPath = (projectId: string) => `/api/v1/projects/${encodeURIComponent(projectId)}`
const recordPath = (recordId: string) => `/api/v1/sample-records/${encodeURIComponent(recordId)}`
const datasetPath = (datasetId: string) => `/api/v1/datasets/${encodeURIComponent(datasetId)}`

export async function fetchSampleRecords(projectId: string): Promise<Mf2SampleRecord[]> {
  const data = await mf1Request<{ records: Mf2SampleRecord[] }>(`${projectPath(projectId)}/sample-records`)
  return data.records
}

export async function fetchSampleRecord(recordId: string): Promise<Mf2SampleRecord> {
  const data = await mf1Request<{ record: Mf2SampleRecord }>(recordPath(recordId))
  return data.record
}

export async function createSampleRecord(projectId: string, input: { chunk_id: string; candidate_ids: string[] }): Promise<Mf2SampleRecord> {
  const data = await mf1Request<{ record: Mf2SampleRecord }>(`${projectPath(projectId)}/sample-records`, {
    method: 'POST', body: JSON.stringify({ ...input, confirmation: 'create-sample-record' }),
  })
  return data.record
}

export async function reviseSampleRecord(recordId: string, input: { expected_revision_no: number; candidate_ids: string[] }): Promise<Mf2SampleRecord> {
  const data = await mf1Request<{ record: Mf2SampleRecord }>(`${recordPath(recordId)}/revisions`, {
    method: 'POST', body: JSON.stringify({ ...input, confirmation: 'revise-sample-record' }),
  })
  return data.record
}

export async function decideSampleRecord(recordId: string, input: { expected_review_revision: number; decision: Mf2RecordDecision; reason: string; local_reviewer_ref: string }): Promise<Mf2SampleRecord> {
  const confirmation = `${input.decision === 'accepted' ? 'approve' : input.decision === 'rejected' ? 'reject' : 'revoke'}-human-local-sample-record`
  const data = await mf1Request<{ record: Mf2SampleRecord }>(`${recordPath(recordId)}/decisions`, {
    method: 'POST', body: JSON.stringify({ ...input, authority_kind: 'human_local', confirmation }),
  })
  return data.record
}

export async function fetchTrainingDatasetEligibility(projectId: string, partitionPlanId: string): Promise<Mf2Eligibility> {
  const query = new URLSearchParams({ partition_plan_id: partitionPlanId })
  const data = await mf1Request<{ eligibility: Mf2Eligibility }>(`${projectPath(projectId)}/training-eligibility?${query}`)
  return data.eligibility
}

export async function validateTrainingDatasetEligibility(projectId: string, partitionPlanId: string): Promise<Mf2Eligibility> {
  const data = await mf1Request<{ eligibility: Mf2Eligibility }>(`${projectPath(projectId)}/datasets/validate`, {
    method: 'POST', body: JSON.stringify({ partition_plan_id: partitionPlanId, confirmation: 'validate-training-dataset-eligibility' }),
  })
  return data.eligibility
}

export async function fetchTrainingDatasets(projectId: string): Promise<Mf2TrainingDataset[]> {
  const data = await mf1Request<{ datasets: Mf2TrainingDataset[] }>(`${projectPath(projectId)}/datasets`)
  return data.datasets
}

export async function fetchTrainingDataset(datasetId: string): Promise<Mf2TrainingDataset> {
  const data = await mf1Request<{ dataset: Mf2TrainingDataset }>(datasetPath(datasetId))
  return data.dataset
}

export async function publishTrainingDataset(projectId: string, partitionPlanId: string): Promise<Mf2TrainingDataset> {
  const data = await mf1Request<{ dataset: Mf2TrainingDataset }>(`${projectPath(projectId)}/datasets/publish`, {
    method: 'POST', body: JSON.stringify({ partition_plan_id: partitionPlanId, confirmation: 'publish-immutable-training-dataset' }),
  })
  return data.dataset
}

export async function validateTrainingDataset(datasetId: string): Promise<Mf2DatasetValidation> {
  const data = await mf1Request<{ validation: Mf2DatasetValidation }>(`${datasetPath(datasetId)}/validate`, {
    method: 'POST', body: JSON.stringify({ confirmation: 'validate-immutable-training-dataset' }),
  })
  return data.validation
}

export async function fetchTrainingDatasetManifest(datasetId: string): Promise<Record<string, unknown>> {
  const data = await mf1Request<{ manifest: Record<string, unknown> }>(`${datasetPath(datasetId)}/manifest`)
  return data.manifest
}
