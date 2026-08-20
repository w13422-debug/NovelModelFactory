import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as autodlApi from '@/api/autodl'
import * as systemApi from '@/api/system'
import * as inferenceApi from '@/api/inference'
import * as evaluationApi from '@/api/evaluation'
import * as trainingApi from '@/api/training'

import App from './App.vue'

vi.mock('@/api/system', () => ({
  fetchMf0Plan: vi.fn(),
  fetchMf0SelectionGenerations: vi.fn(),
  fetchSystemStatus: vi.fn(),
  prepareMf0SelectionGeneration: vi.fn(),
}))

vi.mock('@/api/autodl', () => ({
  confirmAutoDLHostKey: vi.fn(),
  createAutoDLProfile: vi.fn(),
  fetchAutoDLPreflights: vi.fn(),
  fetchAutoDLProfiles: vi.fn(),
  fetchRemoteTask: vi.fn(),
  fetchRemoteTasks: vi.fn(),
  parseAutoDLSshCommand: vi.fn(),
  probeAutoDLHostKey: vi.fn(),
  startAutoDLPreflight: vi.fn(),
  startToolchainBootstrap: vi.fn(),
}))

vi.mock('@/api/inference', () => ({
  fetchInferencePairs: vi.fn(),
  fetchInferenceReadiness: vi.fn(),
  fetchInferencePair: vi.fn(),
  createInferencePair: vi.fn(),
  submitInferenceCandidate: vi.fn(),
}))

vi.mock('@/api/evaluation', () => ({
  fetchSelectionStudies: vi.fn(),
  fetchBlindItem: vi.fn(),
  createSelectionStudy: vi.fn(),
  saveBlindDecision: vi.fn(),
  finalizeSelectionStudy: vi.fn(),
}))

vi.mock('@/api/training', () => ({
  TrainingApiError: class TrainingApiError extends Error {},
  fetchTrainingReadiness: vi.fn(),
  fetchTrainingDatasets: vi.fn(),
  fetchTrainingExperiments: vi.fn(),
  fetchTrainingExperiment: vi.fn(),
  fetchTrainingRuntime: vi.fn(),
  createTrainingExperiment: vi.fn(),
  freezeTrainingExperiment: vi.fn(),
  submitTrainingPhase: vi.fn(),
  fetchTrainingRemoteTask: vi.fn(),
  downloadTrainingArtifact: vi.fn(),
  runLocalGgufSmoke: vi.fn(),
}))

function countText(value: string, needle: string): number {
  return value.split(needle).length - 1
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(inferenceApi.fetchInferencePairs).mockResolvedValue([])
  vi.mocked(inferenceApi.fetchInferenceReadiness).mockResolvedValue({
    selection: null,
    gold: null,
    profile_id: '',
    gates: {
      selection_current: false,
      selection_exact_200: false,
      gold_frozen: false,
      profile_enabled: false,
      host_key_confirmed: false,
      instance_bound: false,
      toolchain_bootstrap_succeeded: false,
      training_preflight_succeeded: false,
    },
    ready: false,
    candidates: [],
    caveat: 'fixture',
  })
  vi.mocked(evaluationApi.fetchSelectionStudies).mockResolvedValue([])
  vi.mocked(trainingApi.fetchTrainingReadiness).mockResolvedValue({
    selected_base: { ready: false, value: null },
    dataset: { ready: false, value: null },
    profile: { ready: false, value: null },
    preflight: { ready: false, value: null },
    bootstrap: { ready: false, value: null },
    ready: false,
  })
  vi.mocked(trainingApi.fetchTrainingDatasets).mockResolvedValue([])
  vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([])
  const profile = {
    id: 'autodl-1',
    name: 'Fixture',
    host: 'connect.example.com',
    port: 22440,
    username: 'root',
    auth_kind: 'password' as const,
    has_credential: true,
    identity_file: null,
    known_hosts_relpath: 'ssh/known-hosts/autodl-1',
    hostkey_algorithm: 'ssh-ed25519',
    hostkey_sha256: 'SHA256:fixture',
    hostkey_confirmed_at: '2026-08-12T00:00:00Z',
    instance_marker: 'a'.repeat(32),
    enabled: true,
    revision: 1,
    created_at: '2026-08-12T00:00:00Z',
    updated_at: '2026-08-12T00:00:00Z',
  }
  const submittingTask = {
    id: 'remote-task-1',
    profile_id: profile.id,
    phase: 'bootstrap_toolchain' as const,
    attempt_no: 1,
    request_id: 'bootstrap-1',
    run_id: 'run-1',
    input_fingerprint: 'b'.repeat(64),
    state: 'submitting' as const,
    queue_seq: 1,
    queue_position: null,
    queue_head_id: null,
    is_queue_head: false,
    active_task_id: 'remote-task-1',
    claimable: false,
    runner_sha256: 'c'.repeat(64),
    toolchain_lock_sha256: 'd'.repeat(64),
    remote_relpath: 'remote-tasks/remote-task-1',
    submission_receipt_relpath: null,
    submission_receipt_sha256: null,
    phase_receipt_relpath: null,
    phase_receipt_sha256: null,
    error_code: null,
    created_at: '2026-08-12T00:00:00Z',
    started_at: null,
    finished_at: null,
  }
  vi.mocked(systemApi.fetchMf0Plan).mockResolvedValue({
    stage: 'MF-0F',
    status: 'preparing_real_validation',
    language: 'zh-CN',
    capability: 'book_atom_extraction',
    default_candidate_id: 'qwen25',
    challenger_candidate_id: 'qwen3',
    candidates: [],
    selection_policy: {
      policy_id: 'fixture',
      state: 'preregistered',
      raw_output_contract: 'book-atom-candidate/v1',
      minimum_works: 5,
      minimum_chunks: 150,
      maximum_chunks: 300,
      training_eligibility: 'never',
    },
    gold_policy: {
      state: 'preregistered',
      record_contract: 'book-atom-candidate/v1',
      authority_kind: 'human_local',
      binder_version: 'mf0-selection-gold-binder/v1',
      training_eligibility: 'never',
    },
    contract_hashes: {},
  })
  vi.mocked(systemApi.fetchMf0SelectionGenerations).mockResolvedValue([])
  vi.mocked(systemApi.fetchSystemStatus).mockResolvedValue({
    status: 'ok',
    product: 'Fixture',
    stage: 'MF-0',
    schemaVersion: '0003',
    version: '0.1.0',
    language: 'zh-CN',
    capability: 'book_atom_extraction',
  })
  vi.mocked(autodlApi.fetchAutoDLPreflights).mockResolvedValue([])
  vi.mocked(autodlApi.fetchAutoDLProfiles).mockResolvedValue([profile])
  vi.mocked(autodlApi.fetchRemoteTask).mockResolvedValue(submittingTask)
  vi.mocked(autodlApi.fetchRemoteTasks).mockResolvedValue([submittingTask])
  vi.mocked(autodlApi.startToolchainBootstrap).mockResolvedValue(submittingTask)
})

describe('AutoDL toolchain workflow', () => {
  it('renders one non-garbled bootstrap and training panel, with a submit reconcile action', async () => {
    const wrapper = mount(App, {
      global: {
        stubs: {
          NConfigProvider: { template: '<div><slot /></div>' },
          NGlobalStyle: true,
        },
      },
    })
    await flushPromises()
    await flushPromises()

    const rendered = wrapper.text()
    expect(countText(rendered, '安装固定工具链')).toBe(1)
    expect(countText(rendered, '训练预检')).toBe(1)
    expect(rendered).not.toMatch(/\?{4,}/)
    expect(rendered).toContain('恢复提交')
    expect(rendered).toContain('MF-1B')
    expect(rendered).toContain('来源、原子候选与人工审核')
    expect(rendered).toContain('raw/parsed/bound 候选')

    const reconcile = wrapper
      .findAll('button')
      .find((button) => button.text().includes('恢复提交'))
    expect(reconcile).toBeDefined()
    await reconcile!.trigger('click')
    await flushPromises()
    expect(autodlApi.startToolchainBootstrap).toHaveBeenCalledWith('autodl-1', 'bootstrap-1')
    expect(autodlApi.fetchRemoteTask).not.toHaveBeenCalled()
  })
})


describe('MF-2 navigation', () => {
  it('opens the independent Training Dataset workbench from the main navigation', async () => {
    const wrapper = mount(App, {
      global: {
        stubs: {
          NConfigProvider: { template: '<div><slot /></div>' },
          NGlobalStyle: true,
        },
      },
    })
    await flushPromises()
    const datasetNav = wrapper.findAll('.nav-item').find((button) => button.text().includes('Training Dataset'))
    expect(datasetNav).toBeDefined()
    await datasetNav!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('完整样本审核与不可变 Training Dataset')
    expect(wrapper.text()).not.toContain('一次性基础模型选型')
  })
})
