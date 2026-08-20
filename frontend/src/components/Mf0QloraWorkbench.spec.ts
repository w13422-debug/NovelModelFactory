import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { AutoDLProfile } from '@/api/autodl'
import * as trainingApi from '@/api/training'

import Mf0QloraWorkbench from './Mf0QloraWorkbench.vue'

vi.mock('@/api/training', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/api/training')>()
  return {
    ...original,
    fetchTrainingReadiness: vi.fn(),
    fetchTrainingTemplates: vi.fn(),
    estimateTraining: vi.fn(),
    fetchTrainingDatasets: vi.fn(),
    fetchTrainingExperiments: vi.fn(),
    fetchTrainingExperiment: vi.fn(),
    fetchTrainingRuntime: vi.fn(),
    createTrainingExperiment: vi.fn(),
    freezeTrainingExperiment: vi.fn(),
    submitTrainingPhase: vi.fn(),
    fetchTrainingRemoteTask: vi.fn(),
    fetchTrainingRemoteTaskEvents: vi.fn(),
    downloadTrainingArtifact: vi.fn(),
    runLocalGgufSmoke: vi.fn(),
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

const secondProfile: AutoDLProfile = {
  ...profile,
  id: 'profile-2',
  name: '第二个 AutoDL',
  known_hosts_relpath: 'ssh/known-hosts/profile-2',
  instance_marker: 'd'.repeat(32),
}

const dataset: trainingApi.TrainingDataset = {
  id: 'dataset-1',
  state: 'frozen',
  manifest_relpath: 'workspace/mf0/training-datasets/dataset-1/manifest.json',
  manifest_sha256: 'a'.repeat(64),
  root_sha256: 'b'.repeat(64),
  snapshot_relpath: 'workspace/mf0/training-datasets/dataset-1/snapshot.json',
  snapshot_sha256: 'c'.repeat(64),
  member_count: 2,
  members: [],
  created_at: '2026-08-12T00:00:00Z',
}

const spec: trainingApi.TrainingSpec = {
  engine: 'llama_factory',
  finetuning_type: 'lora',
  quantization_bit: 4,
  template: 'qwen',
  cutoff_len: 2048,
  learning_rate: '0.0001',
  num_train_epochs: 1,
  per_device_train_batch_size: 1,
  gradient_accumulation_steps: 4,
  seed: 20260812,
  lora_rank: 8,
  lora_alpha: 16,
  lora_dropout: '0.0',
  target_modules: ['q_proj', 'v_proj'],
  warmup_ratio: '0.0',
  logging_steps: 1,
  save_steps: 10,
  save_total_limit: 2,
  bf16: true,
  fp16: false,
  gradient_checkpointing: true,
  world_size: 1,
  deepspeed: 'none',
}

function experiment(state: trainingApi.TrainingExperimentState = 'draft'): trainingApi.TrainingExperiment {
  return {
    id: 'experiment-1',
    state,
    dataset,
    profile_id: profile.id,
    selected_base: {
      study_id: 'study-1',
      pair_id: 'pair-1',
      candidate_id: 'qwen25-7b-instruct',
      repository: 'Qwen/Qwen2.5-7B-Instruct',
      revision: 'd'.repeat(40),
      report_sha256: 'e'.repeat(64),
      report_root_sha256: 'f'.repeat(64),
    },
    spec,
    spec_sha256: '1'.repeat(64),
    toolchain_lock_sha256: '2'.repeat(64),
    created_at: '2026-08-12T00:00:00Z',
    frozen_at: state === 'draft' ? null : '2026-08-12T00:10:00Z',
  }
}

function runtime(
  attempts: trainingApi.TrainingPhaseAttempt[] = [],
  artifacts: trainingApi.TrainingArtifact[] = [],
): trainingApi.TrainingRuntimeSummary {
  return { attempts, artifacts, transfers: [], local_gguf_smokes: [] }
}

function attempt(
  phase: trainingApi.TrainingPhase,
  taskState: trainingApi.TrainingRemoteTaskState,
  attemptNo = 1,
): trainingApi.TrainingPhaseAttempt {
  return {
    id: `attempt-${phase}-${attemptNo}`,
    experiment_id: 'experiment-1',
    remote_task_id: `task-${phase}-${attemptNo}`,
    phase,
    attempt_no: attemptNo,
    resume_of_attempt_id: null,
    input_fingerprint: '3'.repeat(64),
    execution_mode: 'stepwise',
    plan_relpath: `plans/${phase}.json`,
    plan_sha256: '4'.repeat(64),
    plan_root_sha256: '5'.repeat(64),
    created_at: '2026-08-12T00:00:00Z',
    task_state: taskState,
    error_code: taskState === 'resume_available' ? 'interrupted' : null,
    request_id: `request-${phase}-${attemptNo}`,
    started_at: null,
    finished_at: null,
  }
}

const readyReadiness: trainingApi.TrainingReadiness = {
  selected_base: { ready: true, value: experiment().selected_base },
  dataset: { ready: true, value: dataset },
  profile: { ready: true, value: { id: profile.id } },
  preflight: { ready: true, value: { id: 'preflight-1' } },
  bootstrap: { ready: true, value: { id: 'bootstrap-1' } },
  ready: true,
}

function remoteTask(state: trainingApi.TrainingRemoteTaskState = 'running'): trainingApi.TrainingRemoteTask {
  return {
    id: 'task-1',
    profile_id: profile.id,
    phase: 'acquire_base_model',
    attempt_no: 1,
    request_id: 'request-1',
    run_id: 'run-1',
    input_fingerprint: '6'.repeat(64),
    state,
    runner_sha256: '7'.repeat(64),
    toolchain_lock_sha256: '8'.repeat(64),
    remote_relpath: 'jobs/task-1',
    submission_receipt_relpath: null,
    submission_receipt_sha256: null,
    phase_receipt_relpath: null,
    phase_receipt_sha256: null,
    error_code: null,
    created_at: '2026-08-12T00:00:00Z',
    started_at: null,
    finished_at: null,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(trainingApi.fetchTrainingReadiness).mockResolvedValue(readyReadiness)
  vi.mocked(trainingApi.fetchTrainingTemplates).mockResolvedValue({
    schema: 'model-factory-mf5-training-template-catalog/v1',
    catalog_sha256: '9'.repeat(64),
    templates: [{ id: 'general', label: '通用', description: '默认平衡配置', spec }],
  })
  vi.mocked(trainingApi.estimateTraining).mockResolvedValue({
    schema: 'model-factory-mf5-training-estimate/v1',
    method: 'deterministic-conservative-v1',
    template_id: 'general',
    template_catalog_sha256: '9'.repeat(64),
    estimate_sha256: '8'.repeat(64),
    available: { gpu_name: 'Fixture GPU', vram_bytes: 24 * 1024 ** 3, workspace_free_bytes: 200 * 1024 ** 3 },
    estimated: {
      optimizer_steps: 1,
      token_work_upper_bound: 2048,
      training_minutes: 10,
      peak_vram_bytes: 8 * 1024 ** 3,
      peak_disk_bytes: 61 * 1024 ** 3,
      cost: { status: 'unknown', reason: 'no_verified_hourly_rate' },
    },
    dataset: {
      id: dataset.id,
      root_sha256: dataset.root_sha256,
      member_count: 2,
      train_member_count: 1,
    },
    spec_sha256: '7'.repeat(64),
    preflight: { id: 'preflight-1', receipt_sha256: '6'.repeat(64) },
    warnings: [],
    ready: true,
    disclaimer: '资源与时间为冻结输入驱动的保守估算，不是 AutoDL 账单或真实训练结果。',
  })
  vi.mocked(trainingApi.fetchTrainingDatasets).mockResolvedValue([dataset])
  vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([])
  vi.mocked(trainingApi.fetchTrainingRuntime).mockResolvedValue(runtime())
  vi.mocked(trainingApi.fetchTrainingRemoteTaskEvents).mockResolvedValue({
    schema: 'model-factory-mf5-training-event-projection/v1',
    task_id: 'task-acquire_base_model-1',
    attempt_id: 'attempt-acquire_base_model-1',
    available: true,
    generation: 1,
    offset: 256,
    observed_size: 256,
    eof: true,
    last_chunk_sha256: '5'.repeat(64),
    projection: { latest_step: 7, latest_loss: 0.75, peak_vram_bytes: 8 * 1024 ** 3 },
    events: [
      {
        schema: 'nmf-training-event/v1',
        sequence: 1,
        emitted_at: '2026-08-13T00:00:00Z',
        kind: 'log',
        phase: 'acquire_base_model',
        stream: 'stdout',
        level: 'info',
        message: 'Authorization=[REDACTED]',
        step: 7,
        epoch: 1,
        loss: 0.75,
        peak_vram_bytes: 8 * 1024 ** 3,
        checkpoint_step: null,
      },
    ],
  })
})

describe('MF-0 QLoRA workbench', () => {
  it('shows all five readiness gates and keeps draft creation constrained to the fixed spec', async () => {
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    expect(wrapper.text()).toContain('唯一基础模型选择已冻结')
    expect(wrapper.text()).toContain('同一工具链的 training preflight 已成功')
    expect(wrapper.text()).toContain('engine=llama_factory · finetuning_type=lora · quantization_bit=4')
    expect(wrapper.text()).not.toContain('model_name_or_path')
    expect(wrapper.findAll('.qlora-spec-grid input')).not.toHaveLength(0)
    expect(wrapper.findAll('.qlora-readiness article')).toHaveLength(5)
  })

  it('invalidates the local estimate when any frozen input changes', async () => {
    vi.mocked(trainingApi.estimateTraining).mockResolvedValue({
      schema: 'model-factory-mf5-training-estimate/v1',
      method: 'deterministic-conservative-v1',
      template_id: null,
      template_catalog_sha256: 'a'.repeat(64),
      dataset: {
        id: dataset.id,
        root_sha256: dataset.root_sha256,
        member_count: 2,
        train_member_count: 1,
      },
      spec_sha256: 'b'.repeat(64),
      preflight: { id: 'preflight-1', receipt_sha256: 'c'.repeat(64) },
      available: {
        gpu_name: 'Fixture GPU',
        vram_bytes: 24 * 1024 ** 3,
        workspace_free_bytes: 200 * 1024 ** 3,
      },
      estimated: {
        optimizer_steps: 1,
        token_work_upper_bound: 2048,
        training_minutes: 10,
        peak_vram_bytes: 8 * 1024 ** 3,
        peak_disk_bytes: 60 * 1024 ** 3,
        cost: { status: 'unknown', reason: 'no_verified_hourly_rate' },
      },
      warnings: [],
      ready: true,
      disclaimer: 'fixture estimate',
      estimate_sha256: 'd'.repeat(64),
    })
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()
    await wrapper.find('.qlora-estimate button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.qlora-action-row .qlora-primary').attributes('disabled')).toBeUndefined()

    const cutoff = wrapper.find('input[type="number"]')
    await cutoff.setValue('4096')
    await flushPromises()
    expect(wrapper.find('.qlora-estimate dl').exists()).toBe(false)
    expect(wrapper.find('.qlora-action-row .qlora-primary').attributes('disabled')).toBeDefined()
  })

  it('cannot reuse the previous profile estimate when the new profile has no experiment', async () => {
    vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([])
    const oldEstimate = await trainingApi.estimateTraining({
      dataset_id: dataset.id,
      profile_id: profile.id,
      spec,
    })
    vi.mocked(trainingApi.createTrainingExperiment).mockResolvedValue({
      ...experiment(),
      estimate: oldEstimate,
    })
    vi.mocked(trainingApi.fetchTrainingExperiment).mockResolvedValue(experiment())
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile, secondProfile] } })
    await flushPromises()

    await wrapper.find('.qlora-estimate button').trigger('click')
    await flushPromises()
    await wrapper.find('.qlora-action-row .qlora-primary').trigger('click')
    await flushPromises()
    expect(wrapper.find('.qlora-estimate dl').exists()).toBe(true)

    const profileSelect = wrapper.find('.qlora-toolbar select')
    await profileSelect.setValue(secondProfile.id)
    await flushPromises()

    expect(wrapper.find('.qlora-estimate dl').exists()).toBe(false)
    expect(wrapper.find('.qlora-action-row .qlora-primary').attributes('disabled')).toBeDefined()
  })

  it('only selects an MF-2 published dataset and exposes no arbitrary manifest path bypass', async () => {
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    expect(wrapper.find('.qlora-import-row').exists()).toBe(false)
    expect(wrapper.find('input[placeholder*="training-dataset-manifest"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('MF-2 已发布 Training Dataset')
    expect(wrapper.text()).toContain('不接受任意 manifest 路径')
    expect(wrapper.find('.qlora-dataset-row select').exists()).toBe(true)
  })

  it('creates a draft then explicitly freezes it without claiming a remote phase ran', async () => {
    vi.mocked(trainingApi.createTrainingExperiment).mockResolvedValue(experiment())
    vi.mocked(trainingApi.fetchTrainingExperiment).mockResolvedValue(experiment())
    vi.mocked(trainingApi.freezeTrainingExperiment).mockResolvedValue(experiment('frozen'))
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    await wrapper.find('.qlora-estimate button').trigger('click')
    await flushPromises()
    await wrapper.find('.qlora-action-row .qlora-primary').trigger('click')
    await flushPromises()
    expect(trainingApi.createTrainingExperiment).toHaveBeenCalledWith(
      expect.objectContaining({ dataset_id: dataset.id, profile_id: profile.id, spec }),
    )
    expect(wrapper.text()).toContain('尚未冻结配置，也没有提交任何远端训练')

    await wrapper.find('.qlora-action-row .qlora-primary').trigger('click')
    await flushPromises()
    expect(trainingApi.freezeTrainingExperiment).toHaveBeenCalledWith('experiment-1')
    expect(wrapper.text()).toContain('YAML 与命令收据已冻结')
  })

  it('submits only the next fixed phase and reconciles its task through the runtime endpoint', async () => {
    vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([experiment('frozen')])
    vi.mocked(trainingApi.fetchTrainingExperiment).mockResolvedValue(experiment('frozen'))
    vi.mocked(trainingApi.submitTrainingPhase).mockResolvedValue(remoteTask('running'))
    vi.mocked(trainingApi.fetchTrainingRemoteTask).mockResolvedValue(remoteTask('running'))
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    expect(wrapper.text()).toContain('提交 获取固定基础模型')
    await wrapper.find('.qlora-runtime-actions .qlora-primary').trigger('click')
    await flushPromises()
    expect(trainingApi.submitTrainingPhase).toHaveBeenCalledWith('experiment-1', 'acquire_base_model', {
      execution_mode: 'stepwise',
    })

    vi.mocked(trainingApi.fetchTrainingRuntime).mockResolvedValue(
      runtime([attempt('acquire_base_model', 'running')]),
    )
    await wrapper.find('.qlora-runtime-actions .qlora-secondary').trigger('click')
    await flushPromises()
    await wrapper.find('.qlora-phase-list .qlora-secondary').trigger('click')
    await flushPromises()
    expect(trainingApi.fetchTrainingRemoteTask).toHaveBeenCalledWith('task-acquire_base_model-1')
  })

  it('refreshes one attempt log manually and labels it as non-authoritative diagnostics', async () => {
    vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([experiment('running_phase')])
    vi.mocked(trainingApi.fetchTrainingExperiment).mockResolvedValue(experiment('running_phase'))
    vi.mocked(trainingApi.fetchTrainingRuntime).mockResolvedValue(
      runtime([attempt('acquire_base_model', 'running')]),
    )
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    expect(trainingApi.fetchTrainingRemoteTaskEvents).not.toHaveBeenCalled()
    await wrapper.find('.qlora-log-refresh').trigger('click')
    await flushPromises()

    expect(trainingApi.fetchTrainingRemoteTaskEvents).toHaveBeenCalledOnce()
    expect(trainingApi.fetchTrainingRemoteTaskEvents).toHaveBeenCalledWith(
      'task-acquire_base_model-1',
    )
    const projection = wrapper.find('.qlora-event-projection')
    expect(projection.text()).toContain('generation 1 · offset 256/256')
    expect(projection.text()).toContain('step7')
    expect(projection.text()).toContain('loss0.75')
    expect(projection.text()).toContain('8.00 GiB')
    expect(projection.text()).toContain('不决定任务终态')
    expect(projection.text()).toContain('Authorization=[REDACTED]')
  })

  it('shows only server-confirmed resume action and does not invent checkpoint details', async () => {
    vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([experiment('pipeline_failed')])
    vi.mocked(trainingApi.fetchTrainingExperiment).mockResolvedValue(experiment('pipeline_failed'))
    vi.mocked(trainingApi.fetchTrainingRuntime).mockResolvedValue(
      runtime([
        attempt('acquire_base_model', 'succeeded'),
        attempt('prepare_base_gguf', 'succeeded'),
        attempt('train_qlora', 'resume_available'),
      ]),
    )
    vi.mocked(trainingApi.submitTrainingPhase).mockResolvedValue(remoteTask('running'))
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    expect(wrapper.text()).toContain('从完整 checkpoint 续训')
    expect(wrapper.text()).toContain('不会伪造具体 checkpoint 数据')
    await wrapper.find('.qlora-resume').trigger('click')
    await flushPromises()
    expect(trainingApi.submitTrainingPhase).toHaveBeenCalledWith('experiment-1', 'train_qlora', {
      execution_mode: 'stepwise',
      resume_of_attempt_id: 'attempt-train_qlora-1',
    })
  })

  it('downloads only GGUF/JSON files and defers directory artifacts to the model-package stage', async () => {
    const artifact: trainingApi.TrainingArtifact = {
      id: 'artifact-1',
      experiment_id: 'experiment-1',
      phase_attempt_id: 'attempt-gguf',
      kind: 'gguf_q4_k_m',
      format: 'gguf',
      quantization: 'Q4_K_M',
      role: 'merged',
      remote_relpath: 'outputs/merged-q4.gguf',
      local_relpath: null,
      artifact_sha256: 'c'.repeat(64),
      size: 4096,
      generation_no: 1,
      state: 'remote_frozen',
      created_at: '2026-08-12T00:00:00Z',
    }
    const adapter: trainingApi.TrainingArtifact = {
      ...artifact,
      id: 'artifact-adapter',
      kind: 'adapter',
      format: 'safetensors',
      quantization: null,
      remote_relpath: 'outputs/adapter',
    }
    const report: trainingApi.TrainingArtifact = {
      ...artifact,
      id: 'artifact-report',
      kind: 'report',
      format: 'json',
      quantization: null,
      remote_relpath: 'outputs/smoke.json',
    }
    vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([experiment('remote_succeeded')])
    vi.mocked(trainingApi.fetchTrainingExperiment).mockResolvedValue(experiment('remote_succeeded'))
    vi.mocked(trainingApi.fetchTrainingRuntime).mockResolvedValue(runtime([], [artifact, adapter, report]))
    vi.mocked(trainingApi.downloadTrainingArtifact).mockResolvedValue({
      ...artifact,
      state: 'local_verified',
      local_relpath: 'workspace/mf0/training-artifacts/artifact-1.gguf',
    })
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    expect(wrapper.findAll('.qlora-artifact .qlora-primary')).toHaveLength(2)
    expect(wrapper.text()).toContain('模型包阶段逐文件下载')
    await wrapper.findAll('.qlora-artifact .qlora-primary')[0]!.trigger('click')
    await flushPromises()
    expect(trainingApi.downloadTrainingArtifact).toHaveBeenCalledWith('experiment-1', 'artifact-1')
    expect(wrapper.text()).toContain('gguf_smoke')
    expect(wrapper.text()).toContain('不等于最终推荐或最终评测已经完成')
  })

  it('runs local llama-cli smoke only for a locally verified merged Q4_K_M GGUF', async () => {
    const eligible: trainingApi.TrainingArtifact = {
      id: 'artifact-q4',
      experiment_id: 'experiment-1',
      phase_attempt_id: 'attempt-gguf',
      kind: 'gguf_q4_k_m',
      format: 'gguf',
      quantization: 'Q4_K_M',
      role: 'merged',
      remote_relpath: 'outputs/merged-q4.gguf',
      local_relpath: 'workspace/mf0/training-artifacts/artifact-q4.gguf',
      artifact_sha256: 'c'.repeat(64),
      size: 4096,
      generation_no: 1,
      state: 'local_verified',
      created_at: '2026-08-12T00:00:00Z',
    }
    const ineligible = { ...eligible, id: 'artifact-base', role: 'base' as const }
    const receipt: trainingApi.LocalGgufSmokeReceipt = {
      id: 'local-smoke-1',
      schema: 'mf0-local-gguf-smoke/v1',
      state: 'succeeded',
      experiment_id: 'experiment-1',
      artifact_id: eligible.id,
      artifact_role: 'merged_q4_k_m',
      attempt_no: 1,
      llama_cli_path: 'C:\\llama.cpp\\llama-cli.exe',
      llama_cli_sha256: 'd'.repeat(64),
      llama_cpp_revision: 'e'.repeat(40),
      model_sha256: eligible.artifact_sha256,
      prompt: '固定中文 smoke',
      prompt_sha256: 'f'.repeat(64),
      seed: 20260812,
      token_count: 64,
      command: ['llama-cli.exe', '-m', eligible.local_relpath!],
      exit_code: 0,
      stdout_relpath: 'receipts/local-smoke-1.stdout.txt',
      stdout_sha256: '1'.repeat(64),
      stderr_relpath: 'receipts/local-smoke-1.stderr.txt',
      stderr_sha256: '2'.repeat(64),
      receipt_relpath: 'receipts/local-smoke-1.json',
      receipt_sha256: '3'.repeat(64),
      created_at: '2026-08-12T01:00:00Z',
    }
    vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([experiment('downloading')])
    vi.mocked(trainingApi.fetchTrainingExperiment)
      .mockResolvedValueOnce(experiment('downloading'))
      .mockResolvedValue(experiment('local_verified'))
    vi.mocked(trainingApi.fetchTrainingRuntime)
      .mockResolvedValueOnce(runtime([], [eligible, ineligible]))
      .mockResolvedValue({ ...runtime([], [eligible, ineligible]), local_gguf_smokes: [receipt] })
    vi.mocked(trainingApi.runLocalGgufSmoke).mockResolvedValue(receipt)
    window.pywebview = {
      api: {
        select_source_files: vi.fn().mockResolvedValue([]),
        select_model_selection_files: vi.fn().mockResolvedValue([]),
        select_ssh_identity_file: vi.fn().mockResolvedValue(null),
        select_llama_cli_executable: vi.fn().mockResolvedValue('C:\\llama.cpp\\llama-cli.exe'),
      },
    }
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()

    const options = wrapper.findAll('.qlora-local-smoke select option')
    expect(options).toHaveLength(1)
    expect(options[0]!.attributes('value')).toBe(eligible.id)
    expect(wrapper.find('.qlora-local-smoke .qlora-primary').attributes('disabled')).toBeDefined()

    await wrapper.find('.qlora-local-smoke .qlora-secondary').trigger('click')
    await flushPromises()
    expect((wrapper.find('.qlora-local-smoke input').element as HTMLInputElement).value).toBe(
      'C:\\llama.cpp\\llama-cli.exe',
    )
    await wrapper.find('.qlora-local-smoke .qlora-primary').trigger('click')
    await flushPromises()

    expect(trainingApi.runLocalGgufSmoke).toHaveBeenCalledWith('experiment-1', {
      artifact_id: eligible.id,
      llama_cli_path: 'C:\\llama.cpp\\llama-cli.exe',
    })
    expect(wrapper.text()).toContain('本机 llama-cli smoke 已通过')
    expect(wrapper.text()).toContain('local-smoke-1')
    delete window.pywebview
  })

  it('reports busy through flushBeforeClose while a real remote submission is outstanding', async () => {
    vi.mocked(trainingApi.fetchTrainingExperiments).mockResolvedValue([experiment('frozen')])
    vi.mocked(trainingApi.fetchTrainingExperiment).mockResolvedValue(experiment('frozen'))
    let resolveTask!: (task: trainingApi.TrainingRemoteTask) => void
    vi.mocked(trainingApi.submitTrainingPhase).mockReturnValue(
      new Promise((resolve) => {
        resolveTask = resolve
      }),
    )
    const wrapper = mount(Mf0QloraWorkbench, { props: { profiles: [profile] } })
    await flushPromises()
    await wrapper.find('.qlora-runtime-actions .qlora-primary').trigger('click')

    expect(
      (wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose(),
    ).toBe(false)
    resolveTask(remoteTask('running'))
    await flushPromises()
    expect(
      (wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose(),
    ).toBe(true)
  })
})
