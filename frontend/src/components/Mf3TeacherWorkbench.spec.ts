import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as partitionsApi from '@/api/partitions'
import * as teachersApi from '@/api/teachers'
import type {
  Mf3DistillationBatch,
  Mf3DistillationAttempt,
  Mf3ProviderProfile,
  Mf3TeacherProfile,
} from '@/api/teachers'

import Mf3TeacherWorkbench from './Mf3TeacherWorkbench.vue'

vi.mock('@/api/partitions')
vi.mock('@/api/teachers')

const provider: Mf3ProviderProfile = {
  id: 'provider-1', name: '教师 API', kind: 'openai_compatible', deployment: 'remote',
  base_url: 'https://teacher.example/v1', config: { protocol: 'openai-compatible/v1' },
  has_credential: true, enabled: 1, revision: 1, created_at: '', updated_at: '',
}
const teachers: Mf3TeacherProfile[] = [
  {
    id: 'teacher-a', provider_profile_id: provider.id, model_snapshot_id: 'snapshot-1',
    requested_model: 'teacher-a-model', resolved_model: 'teacher-a-model',
    model_revision: 'rev-a', model_family: 'family-a',
    params: { temperature: 0.1, max_output_tokens: 4096 }, params_sha256: 'a'.repeat(64),
    enabled: 1, revision: 1, created_at: '',
  },
  {
    id: 'teacher-b', provider_profile_id: provider.id, model_snapshot_id: 'snapshot-1',
    requested_model: 'teacher-b-model', resolved_model: 'teacher-b-model',
    model_revision: 'rev-b', model_family: 'family-b',
    params: { temperature: 0.1, max_output_tokens: 4096 }, params_sha256: 'b'.repeat(64),
    enabled: 1, revision: 1, created_at: '',
  },
]
const failedAttempt: Mf3DistillationAttempt = {
  id: 'attempt-failed', batch_id: 'batch-1', role_binding_id: 'role-generator',
  teacher_profile_id: 'teacher-a', chunk_id: 'chunk-1', attempt_no: 1,
  request_id: 'request-1', state: 'failed', parse_status: 'not_run', validation_status: 'not_run',
  failure_stage: 'provider', error_code: 'provider_http_error',
  request_sha256: '1'.repeat(64), raw_sha256: null, parsed_sha256: null, filtered_sha256: null,
  resolved_model: 'teacher-a-model', model_revision: 'rev-a', source_sha256: '2'.repeat(64),
  chunk_plan_sha256: '3'.repeat(64), prompt_sha256: '4'.repeat(64),
  schema_sha256: '5'.repeat(64), params_sha256: '6'.repeat(64), atom_attempt_id: null,
  created_at: '', finished_at: '',
}
const succeededAttempt: Mf3DistillationAttempt = {
  ...failedAttempt,
  id: 'attempt-ok', request_id: 'request-2', state: 'succeeded', parse_status: 'passed',
  validation_status: 'passed', failure_stage: null, error_code: null,
  raw_sha256: '7'.repeat(64), parsed_sha256: '8'.repeat(64), filtered_sha256: '9'.repeat(64),
  input_tokens: 200, output_tokens: 80, cost_micros: 360, cost_currency: 'CNY', latency_ms: 987,
  atom_attempt_id: 'atom-attempt-1',
}

const reviewUnits: teachersApi.Mf3CrossReviewUnit[] = [
  {
    id: 'unit-high', batch_id: 'batch-1', target_candidate_id: 'candidate-high',
    state: 'ready_for_human', risk: 'high',
    risk_reasons: ['classification_disagree', 'quote_uncertain'],
    policy_sha256: 'a'.repeat(64), revision: 7, created_at: '2026-08-12T01:00:00Z',
    candidate: {
      id: 'candidate-high', title: '高风险承诺', atom_kind: 'promise',
      binding_status: 'exact_unique', review_state: 'pending', is_current: true,
    },
    validator_receipts: [{
      id: 'validator-1', attempt_id: 'attempt-ok', validator: 'closed_world_exact_quote',
      version: 'v1', input_sha256: '1'.repeat(64), result: 'passed',
      report_asset_relpath: 'teacher-assets/validator/1.json', report_sha256: '2'.repeat(64),
      report_byte_count: 20, created_at: '',
    }],
    review_receipts: [
      {
        id: 'review-quote', unit_id: 'unit-high', reviewer_attempt_id: 'review-attempt-1',
        role: 'quote_verifier', verdict: 'uncertain', dimensions: { quote_exact: false },
        rationale_asset_relpath: 'teacher-assets/review/1.json', rationale_sha256: '3'.repeat(64),
        rationale_byte_count: 20, suggested_candidate_id: null, created_at: '',
      },
      {
        id: 'review-classification', unit_id: 'unit-high', reviewer_attempt_id: 'review-attempt-2',
        role: 'classification_reviewer', verdict: 'disagree', dimensions: { expected: 'decision' },
        rationale_asset_relpath: 'teacher-assets/review/2.json', rationale_sha256: '4'.repeat(64),
        rationale_byte_count: 20, suggested_candidate_id: null, created_at: '',
      },
      {
        id: 'review-judge', unit_id: 'unit-high', reviewer_attempt_id: 'review-attempt-3',
        role: 'final_judge', verdict: 'needs_human', dimensions: {},
        rationale_asset_relpath: 'teacher-assets/review/3.json', rationale_sha256: '5'.repeat(64),
        rationale_byte_count: 20, suggested_candidate_id: null, created_at: '',
      },
    ],
    reviewer_attempts: [],
  },
  {
    id: 'unit-low', batch_id: 'batch-1', target_candidate_id: 'candidate-low',
    state: 'ready_for_human', risk: 'low', risk_reasons: [],
    policy_sha256: 'b'.repeat(64), revision: 4, created_at: '2026-08-12T02:00:00Z',
    candidate: {
      id: 'candidate-low', title: '低风险动作', atom_kind: 'action',
      binding_status: 'exact_unique', review_state: 'pending', is_current: true,
    },
    validator_receipts: [], review_receipts: [{
      id: 'review-low', unit_id: 'unit-low', reviewer_attempt_id: 'review-attempt-low',
      role: 'quote_verifier', verdict: 'agree', dimensions: {},
      rationale_asset_relpath: 'teacher-assets/review/low.json', rationale_sha256: '6'.repeat(64),
      rationale_byte_count: 20, suggested_candidate_id: null, created_at: '',
    }], reviewer_attempts: [],
  },
]

function batch(
  state: Mf3DistillationBatch['state'] = 'draft',
  roleBindings: Mf3DistillationBatch['role_bindings'] = [],
  attempts: Mf3DistillationAttempt[] = [],
  worklist: Mf3DistillationBatch['worklist'] = [],
): Mf3DistillationBatch {
  return {
    id: 'batch-1', project_id: 'project-1', partition_plan_id: 'plan-1',
    purpose: 'train_candidate', dataset_scope_sha256: 'a'.repeat(64),
    prompt_bundle_sha256: 'b'.repeat(64), schema_sha256: 'c'.repeat(64),
    policy_sha256: 'd'.repeat(64), validator_bundle_sha256: 'e'.repeat(64),
    max_calls: 100, max_input_tokens: 1_000_000, max_output_tokens: 500_000,
    max_cost_micros: 2_000_000, budget_currency: 'CNY',
    pricing: { currency: 'CNY', input_cost_micros_per_million: 100, output_cost_micros_per_million: 200 },
    pricing_snapshot_sha256: 'f'.repeat(64), max_attempts_per_cell: 2,
    state, revision: 1, role_bindings: roleBindings, worklist, attempts,
    budget: { calls: 3, input_tokens: 1200, output_tokens: 600, cost_micros: 4800 },
    created_at: '', updated_at: '',
  }
}

const roleBindings: Mf3DistillationBatch['role_bindings'] = [
  ['candidate_generator', 'teacher-a'],
  ['difficult_sample_generator', 'teacher-a'],
  ['quote_verifier', 'teacher-b'],
  ['classification_reviewer', 'teacher-b'],
  ['final_judge', 'teacher-b'],
].map(([role, teacher_profile_id], index) => ({
  id: `role-${index}`, batch_id: 'batch-1', teacher_profile_id,
  role: role as teachersApi.Mf3TeacherRole, prompt_id: `prompt-${role}`,
  prompt_sha256: String(index).repeat(64), ordinal: 1, required: 1, created_at: '',
}))

const worklist: Mf3DistillationBatch['worklist'] = [
  {
    batch_id: 'batch-1', chunk_id: 'chunk-regular',
    generator_role_binding_id: 'role-0', ordinal: 1,
    source_sha256: '1'.repeat(64), chunk_plan_sha256: '2'.repeat(64), created_at: '',
  },
  {
    batch_id: 'batch-1', chunk_id: 'chunk-difficult',
    generator_role_binding_id: 'role-1', ordinal: 2,
    source_sha256: '1'.repeat(64), chunk_plan_sha256: '3'.repeat(64), created_at: '',
  },
]

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(teachersApi.fetchTeacherProviders).mockResolvedValue([provider])
  vi.mocked(teachersApi.fetchTeacherProfiles).mockResolvedValue(teachers)
  vi.mocked(partitionsApi.fetchPartitionPlans).mockResolvedValue([{
    id: 'plan-1', project_id: 'project-1', generation_no: 1, state: 'frozen', revision: 2,
    assignments: [],
  }])
  vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([batch()])
  vi.mocked(teachersApi.fetchReviewQueue).mockResolvedValue({
    items: [],
    summary: { total: 0, low: 0, medium: 0, high: 0, ready_for_human: 0, failed: 0, pending: 0 },
  })
})

async function mountWorkbench(projectId = 'project-1') {
  const wrapper = mount(Mf3TeacherWorkbench, { props: { projectId } })
  await flushPromises()
  return wrapper
}

describe('MF-3 teacher workbench', () => {
  it('clearly requires a selected project but still loads reusable provider profiles', async () => {
    const wrapper = await mountWorkbench('')
    expect(wrapper.text()).toContain('请先选择一个 Model Factory 项目')
    expect(wrapper.text()).toContain('教师 API · 密钥已保存')
    expect(partitionsApi.fetchPartitionPlans).not.toHaveBeenCalled()
    expect(teachersApi.fetchDistillationBatches).not.toHaveBeenCalled()
  })

  it('refreshes a model snapshot and requires selecting a discovered model instead of typing one', async () => {
    vi.mocked(teachersApi.discoverTeacherModels).mockResolvedValue({
      id: 'snapshot-1', provider_profile_id: provider.id, provider_revision: 1,
      resolved_base_url: provider.base_url, models: ['teacher-a-model', 'teacher-b-model'],
      models_sha256: 'a'.repeat(64), raw_asset_relpath: 'teacher-assets/catalog/a.json',
      raw_sha256: 'b'.repeat(64), raw_byte_count: 100, discovered_at: '', created_at: '',
    })
    const wrapper = await mountWorkbench()
    expect(wrapper.find('input[placeholder="仅写入，不回显"]').exists()).toBe(true)
    expect(wrapper.find('input[placeholder="仅写入，不回显"]').attributes('type')).toBe('password')
    expect(wrapper.find('input[aria-label="冻结目录模型"]').exists()).toBe(false)

    await wrapper.find('.refresh-models').trigger('click')
    await flushPromises()
    const modelSelect = wrapper.find('select[aria-label="冻结目录模型"]')
    expect(modelSelect.findAll('option').map((item) => item.text())).toContain('teacher-b-model')
    expect(wrapper.text()).toContain('模型目录已冻结为快照')
    expect(wrapper.text()).toContain('raw bbbbbbbbbbbb…')
  })

  it('clears the API key immediately after create and never renders it again', async () => {
    vi.mocked(teachersApi.createTeacherProvider).mockResolvedValue({ ...provider, id: 'provider-2' })
    const wrapper = await mountWorkbench()
    await wrapper.find('.provider-panel input').setValue('新 Provider')
    const secret = wrapper.find('input[placeholder="仅写入，不回显"]')
    await secret.setValue('sk-never-render-again')
    await wrapper.find('.create-provider').trigger('click')
    await flushPromises()

    expect(teachersApi.createTeacherProvider).toHaveBeenCalledWith(expect.objectContaining({
      api_key: 'sk-never-render-again',
    }))
    expect((secret.element as HTMLInputElement).value).toBe('')
    expect(wrapper.text()).not.toContain('sk-never-render-again')
    expect(wrapper.text()).toContain('API Key 不会在界面或响应中回显')
  })

  it('shows the four-role matrix and enables freeze only after the matrix is complete', async () => {
    const wrapper = await mountWorkbench()
    expect(wrapper.find('.transition-actions button').attributes('disabled')).toBeDefined()
    expect(wrapper.findAll('.role-matrix > div[data-ready="false"]')).toHaveLength(4)

    const complete = batch('draft', roleBindings)
    vi.mocked(teachersApi.fetchDistillationBatch).mockResolvedValue(complete)
    await wrapper.find('.control-panel header .secondary').trigger('click')
    await flushPromises()

    expect(wrapper.findAll('.role-matrix > div[data-ready="true"]')).toHaveLength(4)
    expect(wrapper.find('.transition-actions button').attributes('disabled')).toBeUndefined()
  })

  it('shows budget usage, receipt hashes, failures and emits the resolved candidate jump', async () => {
    vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([
      batch('running', roleBindings, [failedAttempt, succeededAttempt]),
    ])
    vi.mocked(teachersApi.fetchAtomAttemptCandidateIds).mockResolvedValue(['candidate-1'])
    const wrapper = await mountWorkbench()

    expect(wrapper.text()).toContain('3 / 100')
    expect(wrapper.text()).toContain('1200 / 1000000')
    expect(wrapper.text()).toContain('provider · provider_http_error')
    expect(wrapper.text()).toContain('raw 777777777777…')
    expect(wrapper.text()).toContain('987 ms')
    await wrapper.find('.open-candidate').trigger('click')
    await flushPromises()
    expect(teachersApi.fetchAtomAttemptCandidateIds).toHaveBeenCalledWith('atom-attempt-1')
    expect(wrapper.emitted('open-candidate')).toEqual([['candidate-1']])
  })

  it('offers only explicit confirmed-failed reconciliation for unknown generator attempts', async () => {
    const unknownAttempt: Mf3DistillationAttempt = {
      ...failedAttempt,
      id: 'attempt-unknown', request_id: 'request-unknown', state: 'outcome_unknown',
      failure_stage: 'restart_recovery', error_code: 'outcome_unknown_after_restart',
    }
    vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([
      batch('running', roleBindings, [unknownAttempt], worklist),
    ])
    vi.mocked(teachersApi.confirmDistillationAttemptFailed).mockResolvedValue({
      ...unknownAttempt, state: 'failed', failure_stage: 'outcome_reconciliation',
      error_code: 'outcome_confirmed_failed',
    })
    vi.mocked(teachersApi.fetchDistillationBatch).mockResolvedValue(
      batch('running', roleBindings, [{
        ...unknownAttempt, state: 'failed', failure_stage: 'outcome_reconciliation',
        error_code: 'outcome_confirmed_failed',
      }], worklist),
    )
    const wrapper = await mountWorkbench()

    expect(wrapper.text()).not.toContain('确认成功')
    const confirmButton = wrapper.find('[data-state="outcome_unknown"] .confirm-attempt-failed')
    expect(confirmButton.text()).toBe('确认失败（允许重试）')
    await confirmButton.trigger('click')
    await flushPromises()

    expect(teachersApi.confirmDistillationAttemptFailed).toHaveBeenCalledWith(
      'attempt-unknown',
      '用户核对后确认该远端请求未成功',
    )
    expect(wrapper.text()).toContain('已确认失败，可以按相应流程创建新 attempt 重试')
    expect(wrapper.find('.reconcile-batch').exists()).toBe(true)
  })

  it('uses the frozen worklist for both regular and difficult-sample generation', async () => {
    vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([
      batch('running', roleBindings, [], worklist),
    ])
    vi.mocked(teachersApi.generateDistillationChunk).mockResolvedValue(succeededAttempt)
    vi.mocked(teachersApi.fetchDistillationBatch).mockResolvedValue(
      batch('running', roleBindings, [succeededAttempt], worklist),
    )
    const wrapper = await mountWorkbench()

    const bindingSelect = wrapper.find('.generator-binding')
    expect(bindingSelect.findAll('option').map((option) => option.text())).toEqual([
      '请选择',
      '候选生成 · teacher-a-model · family-a · #1',
      '困难样本生成（可选） · teacher-a-model · family-a · #1',
    ])
    expect(wrapper.find('.worklist-chunk').findAll('option').map((option) => option.text())).toEqual([
      '请选择', '#1 · chunk-regular',
    ])

    await bindingSelect.setValue('role-1')
    await flushPromises()
    expect(wrapper.find('.worklist-chunk').findAll('option').map((option) => option.text())).toEqual([
      '请选择', '#2 · chunk-difficult',
    ])
    await wrapper.find('.generate').trigger('click')
    await flushPromises()
    expect(teachersApi.generateDistillationChunk).toHaveBeenCalledWith('batch-1', {
      chunk_id: 'chunk-difficult', role_binding_id: 'role-1',
    })
  })

  it('shows the risk queue, review evidence, judge state and opens the exact candidate', async () => {
    vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([
      batch('completed_with_errors', roleBindings, [succeededAttempt]),
    ])
    vi.mocked(teachersApi.fetchReviewQueue).mockResolvedValue({
      items: reviewUnits,
      summary: { total: 2, low: 1, medium: 0, high: 1, ready_for_human: 2, failed: 0, pending: 0 },
    })
    const wrapper = await mountWorkbench()

    const queue = wrapper.find('[aria-label="交叉复核风险队列"]')
    expect(queue.text()).toContain('高风险承诺')
    expect(queue.text()).toContain('classification_disagree')
    expect(queue.text()).toContain('逐字原文复核 · uncertain')
    expect(queue.text()).toContain('分类复核 · disagree')
    expect(queue.text()).toContain('最终裁决 · needs_human')
    expect(queue.text()).toContain('Judge-C 已触发')
    expect(queue.text()).toContain('低风险动作')
    expect(queue.text()).toContain('Judge-C 未触发（无需）')
    expect(wrapper.text()).toContain('部分复核失败')

    await queue.find('[data-unit-id="unit-high"] .open-review-candidate').trigger('click')
    expect(wrapper.emitted('open-candidate')).toEqual([['candidate-high']])
    expect(teachersApi.fetchAtomAttemptCandidateIds).not.toHaveBeenCalled()
  })

  it('passes risk, state and disagreement filters to the review queue API', async () => {
    const wrapper = await mountWorkbench()
    await wrapper.find('.risk-filter').setValue('high')
    await flushPromises()
    await wrapper.find('.review-state-filter').setValue('ready_for_human')
    await flushPromises()
    await wrapper.find('.disagreement-filter').setValue('true')
    await flushPromises()

    expect(teachersApi.fetchReviewQueue).toHaveBeenLastCalledWith('batch-1', {
      risk: 'high', state: 'ready_for_human', disagreement: true,
    })
  })

  it('retries only failed review units, keeps outcome-unknown gated, and reconciles the batch', async () => {
    const failedUnit: teachersApi.Mf3CrossReviewUnit = {
      ...reviewUnits[0]!, id: 'unit-failed', state: 'failed', risk: null,
      risk_reasons: [], failure_stage: 'classification_review', reviewer_attempts: [failedAttempt],
    }
    const unknownUnit: teachersApi.Mf3CrossReviewUnit = {
      ...reviewUnits[0]!, id: 'unit-unknown', state: 'awaiting_classification_review', risk: null,
      risk_reasons: [], reviewer_attempts: [{ ...failedAttempt, id: 'review-unknown', state: 'outcome_unknown' }],
    }
    vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([
      batch('running', roleBindings, []),
    ])
    vi.mocked(teachersApi.fetchReviewQueue).mockResolvedValue({
      items: [failedUnit, unknownUnit],
      summary: { total: 2, low: 0, medium: 0, high: 0, ready_for_human: 0, failed: 1, pending: 1 },
    })
    vi.mocked(teachersApi.retryCrossReviewUnit).mockResolvedValue({
      ...failedUnit, state: 'awaiting_classification_review', reviewer_attempts: [failedAttempt],
    })
    vi.mocked(teachersApi.reconcileDistillationBatch).mockResolvedValue(batch('running', roleBindings, []))
    const wrapper = await mountWorkbench()

    expect(wrapper.find('[data-unit-id="unit-failed"] .retry-review').attributes('disabled')).toBeUndefined()
    expect(wrapper.find('[data-unit-id="unit-unknown"] .retry-review').exists()).toBe(false)
    expect(wrapper.find('[data-unit-id="unit-unknown"]').text()).toContain('结果未知，必须先对账')
    await wrapper.find('[data-unit-id="unit-failed"] .retry-review').trigger('click')
    await flushPromises()
    expect(teachersApi.retryCrossReviewUnit).toHaveBeenCalledWith('unit-failed', expect.objectContaining({
      request_id: expect.stringMatching(/^mf3-review-retry-/),
    }))
    await wrapper.find('.reconcile-batch').trigger('click')
    await flushPromises()
    expect(teachersApi.reconcileDistillationBatch).toHaveBeenCalledWith('batch-1')
  })

  it('blocks close while a cross-review candidate ID is an unsaved draft', async () => {
    vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([
      batch('running', roleBindings, []),
    ])
    const wrapper = await mountWorkbench()
    const vm = wrapper.vm as unknown as { flushBeforeClose: () => boolean }
    expect(vm.flushBeforeClose()).toBe(true)
    await wrapper.find('.review-start-form input').setValue('candidate-draft')
    expect(vm.flushBeforeClose()).toBe(false)
  })

  it('prevents freeze before the reviewer matrix contains another model family', async () => {
    const sameFamily = roleBindings.map((binding) => ({ ...binding, teacher_profile_id: 'teacher-a' }))
    vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([batch('draft', sameFamily)])
    const wrapper = await mountWorkbench()

    expect(wrapper.find('.family-gate').text()).toContain('至少一个复核/裁决角色必须使用不同模型家族')
    expect(wrapper.find('.transition-actions button').attributes('disabled')).toBeDefined()
  })

  it.each([
    ['completed', '机器复核已完成'],
    ['completed_with_errors', '部分复核失败'],
    ['budget_exhausted', '预算已耗尽'],
    ['failed', '批次失败'],
    ['cancelled', '批次已取消'],
  ] as const)('explains the %s terminal state without presenting it as human approval', async (state, label) => {
    vi.mocked(teachersApi.fetchDistillationBatches).mockResolvedValue([batch(state, roleBindings)])
    const wrapper = await mountWorkbench()
    expect(wrapper.text()).toContain(label)
    expect(wrapper.text()).toContain('不代表人工批准')
    if (state !== 'completed_with_errors') {
      expect(wrapper.find('.retry-review').exists()).toBe(false)
    }
  })

  it('blocks close while dirty and while an async provider save is running', async () => {
    const wrapper = await mountWorkbench()
    const vm = wrapper.vm as unknown as { flushBeforeClose: () => boolean }
    expect(vm.flushBeforeClose()).toBe(true)
    await wrapper.find('.provider-panel input').setValue('正在修改')
    expect(vm.flushBeforeClose()).toBe(false)

    let resolveProvider!: (value: Mf3ProviderProfile) => void
    vi.mocked(teachersApi.createTeacherProvider).mockReturnValue(new Promise((resolve) => {
      resolveProvider = resolve
    }))
    await wrapper.find('input[placeholder="仅写入，不回显"]').setValue('sk-pending')
    await wrapper.find('.create-provider').trigger('click')
    expect(vm.flushBeforeClose()).toBe(false)
    resolveProvider({ ...provider, id: 'provider-pending' })
    await flushPromises()
    expect(vm.flushBeforeClose()).toBe(true)
  })
})
