import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { AutoDLProfile } from '@/api/autodl'
import * as inferenceApi from '@/api/inference'

import Mf0InferenceWorkbench from './Mf0InferenceWorkbench.vue'

vi.mock('@/api/inference', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/api/inference')>()
  return {
    ...original,
    createInferencePair: vi.fn(),
    fetchInferencePair: vi.fn(),
    fetchInferencePairs: vi.fn(),
    fetchInferenceReadiness: vi.fn(),
    submitInferenceCandidate: vi.fn(),
  }
})

const profile: AutoDLProfile = {
  id: 'profile-1',
  name: '真实 AutoDL',
  host: 'connect.example.com',
  port: 22440,
  username: 'root',
  auth_kind: 'password',
  has_credential: true,
  identity_file: null,
  known_hosts_relpath: 'ssh/known-hosts/profile-1',
  hostkey_algorithm: 'ssh-ed25519',
  hostkey_sha256: 'SHA256:fixture',
  hostkey_confirmed_at: '2026-08-12T00:00:00Z',
  instance_marker: 'a'.repeat(32),
  enabled: true,
  revision: 1,
  created_at: '2026-08-12T00:00:00Z',
  updated_at: '2026-08-12T00:00:00Z',
}

const candidates = [
  {
    candidate_id: 'qwen25-7b-instruct',
    repository: 'Qwen/Qwen2.5-7B-Instruct',
    revision: 'a'.repeat(40),
    thinking: 'not_applicable',
  },
  {
    candidate_id: 'qwen3-8b-nonthinking',
    repository: 'Qwen/Qwen3-8B',
    revision: 'b'.repeat(40),
    thinking: 'disabled',
  },
]

const readiness: inferenceApi.Mf0InferenceReadiness = {
  selection: {
    generation_id: 'selection-1',
    root_sha256: 'c'.repeat(64),
    manifest_sha256: 'd'.repeat(64),
    chunk_count: 200,
    contract_status: 'current',
  },
  gold: {
    gold_generation_id: 'gold-1',
    selection_generation_id: 'selection-1',
    root_sha256: 'e'.repeat(64),
    manifest_sha256: 'f'.repeat(64),
    record_count: 200,
    item_count: 37,
    state: 'frozen',
  },
  profile_id: profile.id,
  gates: {
    selection_current: true,
    selection_exact_200: true,
    gold_frozen: true,
    profile_enabled: true,
    host_key_confirmed: true,
    instance_bound: true,
    toolchain_bootstrap_succeeded: true,
    training_preflight_succeeded: true,
  },
  ready: true,
  candidates,
  caveat: '真实输出完成前，不得创建盲评或推荐。',
}

function run(candidateIndex: number, state: inferenceApi.Mf0InferenceRemoteState = 'planned') {
  const candidate = candidates[candidateIndex]
  return {
    plan_run_id: `plan-run-${candidateIndex + 1}`,
    candidate_id: candidate.candidate_id,
    repository: candidate.repository,
    revision: candidate.revision,
    state,
    remote_task_id: state === 'planned' ? null : `task-${candidateIndex + 1}`,
    completed_chunks: state === 'succeeded' ? 200 : 0,
    total_chunks: 200,
    output_manifest_sha256: state === 'succeeded' ? String(candidateIndex + 1).repeat(64) : null,
    error_code: null,
    request_id: state === 'planned' ? null : `request-${candidateIndex + 1}`,
  }
}

function pair(
  firstState: inferenceApi.Mf0InferenceRemoteState = 'planned',
  secondState: inferenceApi.Mf0InferenceRemoteState = 'planned',
): inferenceApi.Mf0InferencePair {
  const ready = firstState === 'succeeded' && secondState === 'succeeded'
  return {
    id: 'pair-1',
    profile_id: profile.id,
    selection_generation_id: 'selection-1',
    gold_generation_id: 'gold-1',
    runtime_manifest_sha256: 'd'.repeat(64),
    state: ready ? 'outputs_ready' : firstState === 'planned' ? 'planned' : 'running',
    two_real_outputs_ready: ready,
    created_at: '2026-08-12T00:00:00Z',
    runs: [run(0, firstState), run(1, secondState)],
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(inferenceApi.fetchInferenceReadiness).mockResolvedValue(readiness)
  vi.mocked(inferenceApi.fetchInferencePairs).mockResolvedValue([])
})

describe('MF-0 real inference workbench', () => {
  it('shows every readiness gate and blocks pair creation when one gate fails', async () => {
    vi.mocked(inferenceApi.fetchInferenceReadiness).mockResolvedValue({
      ...readiness,
      ready: false,
      gates: { ...readiness.gates, training_preflight_succeeded: false },
    })
    const wrapper = mount(Mf0InferenceWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    expect(wrapper.text()).toContain('BLOCKED')
    expect(wrapper.text()).toContain('真实 training preflight 已成功')
    expect(wrapper.text()).toContain('不评分 · 不盲评 · 不形成推荐')
    expect(wrapper.find('.pair-create-row input').attributes('disabled')).toBeDefined()
    expect(wrapper.find('.pair-create-row button').attributes('disabled')).toBeDefined()
  })

  it('requires explicit confirmation and binds pair creation to readiness selection and Gold', async () => {
    vi.mocked(inferenceApi.createInferencePair).mockResolvedValue(pair())
    const wrapper = mount(Mf0InferenceWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    const create = wrapper.find('.pair-create-row button')
    expect(create.attributes('disabled')).toBeDefined()
    await wrapper.find('.pair-create-row input').setValue(true)
    expect(create.attributes('disabled')).toBeUndefined()
    await create.trigger('click')
    await flushPromises()

    expect(inferenceApi.createInferencePair).toHaveBeenCalledWith({
      profile_id: profile.id,
      selection_generation_id: 'selection-1',
      gold_generation_id: 'gold-1',
    })
    expect(wrapper.text()).toContain('尚未产生任何模型输出')
    expect(wrapper.text()).toContain('0/200')
  })

  it('submits the fixed baseline first, refreshes it to success, then enables the challenger', async () => {
    vi.mocked(inferenceApi.fetchInferencePairs).mockResolvedValue([pair()])
    vi.mocked(inferenceApi.submitInferenceCandidate)
      .mockResolvedValueOnce(pair('running', 'planned'))
      .mockResolvedValueOnce(pair('succeeded', 'running'))
    vi.mocked(inferenceApi.fetchInferencePair).mockResolvedValue(pair('succeeded', 'planned'))
    const wrapper = mount(Mf0InferenceWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    const submit = () => wrapper.find('.pair-actions .inference-primary')
    expect(submit().text()).toContain('qwen25-7b-instruct')
    await submit().trigger('click')
    await flushPromises()
    expect(inferenceApi.submitInferenceCandidate).toHaveBeenCalledWith(
      'pair-1',
      'qwen25-7b-instruct',
      undefined,
    )
    expect(submit().attributes('disabled')).toBeDefined()

    await wrapper.find('.pair-panel > header .inference-secondary').trigger('click')
    await flushPromises()
    expect(inferenceApi.fetchInferencePair).toHaveBeenCalledWith('pair-1')
    expect(submit().text()).toContain('qwen3-8b-nonthinking')
    await submit().trigger('click')
    await flushPromises()
    expect(inferenceApi.submitInferenceCandidate).toHaveBeenLastCalledWith(
      'pair-1',
      'qwen3-8b-nonthinking',
      undefined,
    )
  })

  it('shows frozen output hashes without claiming scoring, blind review, or recommendation', async () => {
    vi.mocked(inferenceApi.fetchInferencePairs).mockResolvedValue([pair('succeeded', 'succeeded')])
    const wrapper = mount(Mf0InferenceWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    expect(wrapper.text()).toContain('两份真实输出已冻结')
    expect(wrapper.text()).toContain('200/200')
    expect(wrapper.text()).toContain('输出未评分、未盲评、未形成推荐')
    expect(wrapper.text()).toContain('Qwen2.5 仍是唯一默认模型')
    expect(wrapper.text()).not.toContain('开始盲评')
    expect(wrapper.findAll('[role="progressbar"]')).toHaveLength(2)
  })

  it('reports busy through flushBeforeClose while a real pair is being created', async () => {
    let resolvePair!: (value: inferenceApi.Mf0InferencePair) => void
    vi.mocked(inferenceApi.createInferencePair).mockReturnValue(
      new Promise((resolve) => {
        resolvePair = resolve
      }),
    )
    const wrapper = mount(Mf0InferenceWorkbench, { props: { profiles: [profile] } })
    await flushPromises()
    await wrapper.find('.pair-create-row input').setValue(true)
    await wrapper.find('.pair-create-row button').trigger('click')

    expect(
      (wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose(),
    ).toBe(false)
    resolvePair(pair())
    await flushPromises()
    expect(
      (wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose(),
    ).toBe(true)
  })
})
