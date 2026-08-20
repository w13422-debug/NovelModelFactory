import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as datasetsApi from '@/api/datasets'
import * as candidatesApi from '@/api/candidates'
import * as partitionsApi from '@/api/partitions'
import * as projectsApi from '@/api/projects'
import Mf2DatasetWorkbench from './Mf2DatasetWorkbench.vue'

vi.mock('@/api/datasets')
vi.mock('@/api/candidates')
vi.mock('@/api/partitions')
vi.mock('@/api/projects')

const reason = (code: string, message: string): datasetsApi.Mf2Reason => ({ code, message, details: {} })
const finding = (status: 'computed' | 'partial', count = 0): datasetsApi.Mf2FindingDiagnostic => ({
  status, findings: Array.from({ length: count }, (_, index) => ({ index })),
})

const record: datasetsApi.Mf2SampleRecord = {
  id: 'record-1', project_id: 'project-1', document_id: 'document-1', chunk_id: 'chunk-1', root_id: 'root-1',
  parent_revision_id: null, revision_no: 1, target_asset_relpath: 'sample-record-assets/a.json',
  target_asset_sha256: 'a'.repeat(64), target_asset_byte_count: 100,
  target_items_count: 1, review_state: 'pending', review_revision: 1,
  target: { schema: 'book-atom-candidate/v1', items: [{}] },
  candidate_ids: ['candidate-1'], candidates: [{
    id: 'candidate-1', chunk_id: 'chunk-1', title: '承诺', atom_kind: 'promise',
    review_state: 'accepted', binding_status: 'exact_unique', is_current: true,
  }], decisions: [], lineage: [], is_current: true,
  eligibility: { eligible: false, reasons: [reason('record_not_accepted', 'record 尚未获得 human_local 批准')] }, created_at: '',
}

const diagnostics: datasetsApi.Mf2EligibilityDiagnostics = {
  source_hash_duplicates: finding('computed'), work_identity_mapping: finding('computed'),
  alias_edition_mapping: finding('partial'), chinese_ngram_contamination: { ...finding('computed', 1), ngram_length: 16 },
  quote_chunk_overlap: finding('partial'),
  distributions: { status: 'computed', record_count: 1, empty_sample_count: 0, difficult_sample_count: 0, risk: { high: 1 }, atom_kind: { promise: 1 } },
  sealed_test_assignments: { status: 'computed', targets_included: false, items: [{ work_id: 'test-work', identity_key: 'test-book', state: 'sealed_assignment_only' }] },
}

const eligibility: datasetsApi.Mf2Eligibility = {
  schema: 'model-factory-mf2-eligibility/v1', project_id: 'project-1', partition_plan_id: 'plan-1',
  partition_plan_root_sha256: 'f'.repeat(64), eligible: false,
  blockers: [reason('record_not_accepted', 'chunk not approved')], warnings: [],
  records: [{ record_id: record.id, chunk_id: record.chunk_id, work_id: 'work-train', split: 'train', target_items_count: 1, review_state: 'pending', eligible: false, reasons: [reason('record_not_accepted', 'chunk not approved')] }],
  diagnostics,
}

const dataset: datasetsApi.Mf2TrainingDataset = {
  id: 'dataset-1', project_id: 'project-1', partition_plan_id: 'plan-1', purpose: 'training',
  generation_no: 1, state: 'frozen', manifest_relpath: 'datasets/1/manifest.json',
  manifest_sha256: 'b'.repeat(64), root_sha256: 'c'.repeat(64),
  validation_report_relpath: 'datasets/1/validation-report.json', validation_report_sha256: 'e'.repeat(64),
  member_count: 1, frozen_at: '',
  splits: [{ dataset_id: 'dataset-1', work_id: 'work-train', split: 'train', assignment_reason: 'fixture' }],
  members: [{ dataset_id: 'dataset-1', ordinal: 0, sample_id: 'sample-1', sample_record_id: record.id, work_id: 'work-train', chunk_id: 'chunk-1', split: 'train', record_sha256: 'd'.repeat(64) }],
  validations: [{ id: 'validation-1', dataset_id: 'dataset-1', validator: 'mf2-local-authority-validator', version: '1', result: 'passed', report_asset_relpath: 'datasets/1/validation-report.json', report_sha256: 'e'.repeat(64), created_at: '' }],
  created_at: '',
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(projectsApi.fetchProjects).mockResolvedValue([])
  vi.mocked(partitionsApi.fetchPartitionPlans).mockResolvedValue([{ id: 'plan-1', project_id: 'project-1', generation_no: 1, state: 'frozen', revision: 1, assignments: [] }])
  vi.mocked(datasetsApi.fetchTrainingDatasets).mockResolvedValue([dataset])
  vi.mocked(datasetsApi.fetchTrainingDatasetEligibility).mockResolvedValue(eligibility)
  vi.mocked(datasetsApi.fetchSampleRecords).mockResolvedValue([record])
  vi.mocked(datasetsApi.fetchTrainingDataset).mockResolvedValue(dataset)
  vi.mocked(datasetsApi.fetchTrainingDatasetManifest).mockResolvedValue({ schema: 'training-dataset-manifest/v1', root_sha256: dataset.root_sha256 })
  vi.mocked(candidatesApi.fetchProjectCandidates).mockResolvedValue(record.candidates.map((candidate) => ({
    id: candidate.id, attempt_id: 'attempt-1', project_id: 'project-1', document_id: 'document-1', chunk_id: candidate.chunk_id,
    root_id: candidate.id, parent_revision_id: null, revision_no: 1, ordinal: 0,
    binding_status: candidate.binding_status, review_state: candidate.review_state, review_revision: 1,
    title: candidate.title, atom_kind: candidate.atom_kind as candidatesApi.Mf1AtomKind, is_current: candidate.is_current,
  })))
})

async function mountWorkbench() {
  const wrapper = mount(Mf2DatasetWorkbench, { props: { projectId: 'project-1' } })
  await flushPromises()
  await flushPromises()
  return wrapper
}

describe('MF-2 Dataset workbench', () => {
  it('shows reason objects and truthfully distinguishes partial QC from a complete pass', async () => {
    const wrapper = await mountWorkbench()
    expect(wrapper.text()).toContain('record_not_accepted')
    expect(wrapper.text()).toContain('chunk not approved')
    expect(wrapper.text()).toContain('部分计算')
    expect(wrapper.text()).toContain('work-train → train')
    expect(wrapper.text()).toContain('Risk')
    expect(wrapper.text()).toContain('high=1')
    expect(wrapper.text()).toContain('promise=1')
    expect(wrapper.text()).toContain('不能视为完整通过')
    expect(wrapper.text()).toContain('sealed test assignments')
    expect(wrapper.text()).toContain('未包含 target')
  })

  it('creates a full record, allows an empty target, and requires human decision separately', async () => {
    vi.mocked(datasetsApi.reviseSampleRecord).mockResolvedValue({ ...record, revision_no: 2, target_items_count: 0, candidate_ids: [] })
    vi.mocked(datasetsApi.decideSampleRecord).mockResolvedValue({ ...record, review_state: 'accepted', review_revision: 2 })
    const wrapper = await mountWorkbench()
    const checkbox = wrapper.find('.mf2-candidates input[type="checkbox"]')
    await checkbox.setValue(false)
    const revise = wrapper.get('[data-testid="mf2-revise-record"]')
    await revise.trigger('click')
    await flushPromises()
    expect(datasetsApi.reviseSampleRecord).toHaveBeenCalledWith(record.id, { expected_revision_no: 1, candidate_ids: [] })
    const approve = wrapper.get('[data-testid="mf2-approve-record"]')
    await approve.trigger('click')
    await flushPromises()
    expect(datasetsApi.decideSampleRecord).toHaveBeenCalledWith(record.id, expect.objectContaining({ decision: 'accepted', local_reviewer_ref: 'local-author' }))
  })

  it('derives missing chunks from blockers and offers project candidates before creating a record', async () => {
    const missing = reason('sample_record_missing', 'chunk has no record')
    missing.details = { chunk_id: 'chunk-2', work_id: 'work-train', split: 'train' }
    vi.mocked(datasetsApi.fetchTrainingDatasetEligibility).mockResolvedValue({ ...eligibility, blockers: [missing] })
    vi.mocked(candidatesApi.fetchProjectCandidates).mockResolvedValue([{
      id: 'candidate-2', attempt_id: 'attempt-2', project_id: 'project-1', document_id: 'document-1', chunk_id: 'chunk-2',
      root_id: 'candidate-2', parent_revision_id: null, revision_no: 1, ordinal: 0, binding_status: 'exact_unique',
      review_state: 'accepted', review_revision: 1, title: '缺失 chunk 候选', atom_kind: 'promise', is_current: true,
    }])
    vi.mocked(datasetsApi.createSampleRecord).mockResolvedValue({ ...record, id: 'record-2', chunk_id: 'chunk-2', candidate_ids: ['candidate-2'] })
    const wrapper = await mountWorkbench()
    expect(wrapper.text()).toContain('chunk-2')
    expect(wrapper.text()).toContain('缺失 chunk 候选')
    const checkboxes = wrapper.findAll('.mf2-candidates input[type="checkbox"]')
    await checkboxes.at(-1)!.setValue(true)
    await wrapper.get('[data-testid="mf2-create-record"]').trigger('click')
    await flushPromises()
    expect(datasetsApi.createSampleRecord).toHaveBeenCalledWith('project-1', { chunk_id: 'chunk-2', candidate_ids: ['candidate-2'] })
  })

  it('requires eligibility plus explicit publish confirmation and exposes busy/dirty close gate', async () => {
    vi.mocked(datasetsApi.fetchTrainingDatasetEligibility).mockResolvedValue({ ...eligibility, eligible: true, blockers: [] })
    vi.mocked(datasetsApi.publishTrainingDataset).mockResolvedValue(dataset)
    const wrapper = await mountWorkbench()
    const publish = wrapper.get('[data-testid="mf2-publish"]')
    expect(publish.attributes('disabled')).toBeDefined()
    await wrapper.find('.mf2-publish input').setValue(true)
    expect((wrapper.vm as unknown as { flushBeforeClose(): boolean }).flushBeforeClose()).toBe(false)
    expect(publish.attributes('disabled')).toBeUndefined()
    await publish.trigger('click')
    await flushPromises()
    expect(datasetsApi.publishTrainingDataset).toHaveBeenCalledWith('project-1', 'plan-1')
  })

  it('runs authoritative validation and shows the immutable manifest and member authority', async () => {
    vi.mocked(datasetsApi.validateTrainingDatasetEligibility).mockResolvedValue({ ...eligibility, eligible: true, blockers: [] })
    vi.mocked(datasetsApi.validateTrainingDataset).mockResolvedValue({ schema: 'model-factory-mf2-dataset-validation/v1', dataset_id: dataset.id, result: 'passed', errors: [], root_sha256: dataset.root_sha256, manifest_sha256: dataset.manifest_sha256, diagnostics })
    const wrapper = await mountWorkbench()
    const validateEligibility = wrapper.get('[data-testid="mf2-validate-eligibility"]')
    await validateEligibility.trigger('click')
    await flushPromises()
    expect(datasetsApi.validateTrainingDatasetEligibility).toHaveBeenCalledWith('project-1', 'plan-1')
    expect(wrapper.text()).toContain('training-dataset-manifest/v1')
    expect(wrapper.text()).toContain('sample-1')
    const validateDataset = wrapper.get('[data-testid="mf2-validate-published"]')
    await validateDataset.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('不可变 Dataset root、成员与 split 已重新验证。')
  })
})
