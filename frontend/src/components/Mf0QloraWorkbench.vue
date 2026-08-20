<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import type { AutoDLProfile } from '@/api/autodl'
import {
  TrainingApiError,
  createTrainingExperiment,
  estimateTraining,
  downloadTrainingArtifact,
  fetchTrainingDatasets,
  fetchTrainingExperiment,
  fetchTrainingExperiments,
  fetchTrainingTemplates,
  fetchTrainingReadiness,
  fetchTrainingRemoteTask,
  fetchTrainingRemoteTaskEvents,
  fetchTrainingRuntime,
  freezeTrainingExperiment,
  runLocalGgufSmoke,
  submitTrainingPhase,
  type LocalGgufSmokeReceipt,
  type TrainingArtifact,
  type TrainingExecutionMode,
  type TrainingExperiment,
  type TrainingEstimate,
  type TrainingEvent,
  type TrainingEventProjection,
  type TrainingPhase,
  type TrainingPhaseAttempt,
  type TrainingRemoteTask,
  type TrainingRuntimeSummary,
  type TrainingSpec,
  type TrainingTemplate,
} from '@/api/training'

const props = defineProps<{ profiles: AutoDLProfile[] }>()

const phaseOrder: TrainingPhase[] = [
  'acquire_base_model',
  'prepare_base_gguf',
  'train_qlora',
  'merge_lora',
  'convert_gguf',
  'quantize_gguf',
  'gguf_smoke',
]

const phaseLabels: Record<TrainingPhase, string> = {
  acquire_base_model: '获取固定基础模型',
  prepare_base_gguf: '准备基础 GGUF',
  train_qlora: '执行 QLoRA 训练',
  merge_lora: '合并 LoRA',
  convert_gguf: '转换 merged GGUF',
  quantize_gguf: '量化 Q4_K_M',
  gguf_smoke: 'GGUF 加载 smoke',
}

const readinessLabels = {
  selected_base: '唯一基础模型选择已冻结',
  dataset: '训练 Dataset 已冻结',
  profile: 'AutoDL Profile 已启用并绑定实例',
  preflight: '同一工具链的 training preflight 已成功',
  bootstrap: '同一工具链的 bootstrap 已成功',
} as const

const defaultSpec = (): TrainingSpec => ({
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
})

const selectedProfileId = ref('')
const selectedDatasetId = ref('')
const selectedExperimentId = ref('')
const llamaCliPath = ref('')
const selectedSmokeArtifactId = ref('')
const executionMode = ref<TrainingExecutionMode>('stepwise')
const spec = ref<TrainingSpec>(defaultSpec())
const templates = ref<TrainingTemplate[]>([])
const selectedTemplateId = ref<TrainingTemplate['id'] | ''>('')
const estimate = ref<TrainingEstimate | null>(null)
const readiness = ref<Awaited<ReturnType<typeof fetchTrainingReadiness>> | null>(null)
const datasets = ref<Awaited<ReturnType<typeof fetchTrainingDatasets>>>([])
const experiments = ref<TrainingExperiment[]>([])
const runtime = ref<TrainingRuntimeSummary>({
  attempts: [],
  artifacts: [],
  transfers: [],
  local_gguf_smokes: [],
})
const lastTask = ref<TrainingRemoteTask | null>(null)
const eventTaskId = ref('')
const eventProjection = ref<TrainingEventProjection | null>(null)
const projectedEvents = ref<TrainingEvent[]>([])
const busy = ref(false)
const error = ref('')
const notice = ref('')
let loadVersion = 0

const selectedProfile = computed(
  () => props.profiles.find((profile) => profile.id === selectedProfileId.value) ?? null,
)
const currentExperiment = computed(
  () => experiments.value.find((item) => item.id === selectedExperimentId.value) ?? null,
)
const readinessRows = computed(() =>
  readiness.value
    ? (Object.entries(readinessLabels) as Array<[keyof typeof readinessLabels, string]>).map(
        ([id, label]) => ({ id, label, ready: readiness.value![id].ready }),
      )
    : [],
)
const hasDraft = computed(() => currentExperiment.value?.state === 'draft')
const isFrozenOrBeyond = computed(
  () => Boolean(currentExperiment.value && currentExperiment.value.state !== 'draft'),
)
const orderedAttempts = computed(() =>
  [...runtime.value.attempts].sort((left, right) => {
    const phaseDiff = phaseOrder.indexOf(left.phase) - phaseOrder.indexOf(right.phase)
    return phaseDiff || left.attempt_no - right.attempt_no
  }),
)
const latestAttemptsByPhase = computed(() => {
  const latest = new Map<TrainingPhase, TrainingPhaseAttempt>()
  for (const attempt of orderedAttempts.value) {
    const existing = latest.get(attempt.phase)
    if (!existing || attempt.attempt_no > existing.attempt_no) latest.set(attempt.phase, attempt)
  }
  return latest
})
const activeAttempt = computed(() =>
  orderedAttempts.value.find((attempt) =>
    ['queued', 'submitting', 'running', 'remote_unknown', 'cancelling'].includes(attempt.task_state),
  ),
)
const nextPhase = computed<TrainingPhase | null>(() => {
  if (!currentExperiment.value || !isFrozenOrBeyond.value || activeAttempt.value) return null
  for (const phase of phaseOrder) {
    const latest = latestAttemptsByPhase.value.get(phase)
    if (!latest) return phase
    if (latest.task_state !== 'succeeded') return null
  }
  return null
})
const resumableAttempt = computed(() => {
  const attempt = latestAttemptsByPhase.value.get('train_qlora')
  return attempt?.task_state === 'resume_available' ? attempt : null
})
const canCreateExperiment = computed(
  () =>
    Boolean(
      selectedProfileId.value &&
        selectedDatasetId.value &&
        readiness.value?.ready &&
        estimate.value?.ready,
    ) && !busy.value,
)
const canFreeze = computed(() => hasDraft.value && !busy.value)
const canSubmitPhase = computed(() => Boolean(nextPhase.value) && !busy.value)
const canResume = computed(() => Boolean(resumableAttempt.value) && !busy.value)
const localSmokeArtifacts = computed(() =>
  runtime.value.artifacts.filter(
    (artifact) =>
      artifact.state === 'local_verified' &&
      artifact.kind === 'gguf_q4_k_m' &&
      artifact.format.toLowerCase() === 'gguf' &&
      artifact.quantization === 'Q4_K_M' &&
      artifact.role === 'merged',
  ),
)
const selectedSmokeArtifact = computed(
  () =>
    localSmokeArtifacts.value.find((artifact) => artifact.id === selectedSmokeArtifactId.value) ??
    null,
)
const canRunLocalSmoke = computed(
  () => Boolean(currentExperiment.value && selectedSmokeArtifact.value && llamaCliPath.value.trim()) && !busy.value,
)

function shortHash(value: string | null | undefined): string {
  return value ? `${value.slice(0, 12)}…${value.slice(-8)}` : '—'
}

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value < 0) return '—'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`
  if (value < 1024 * 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(1)} MiB`
  return `${(value / (1024 * 1024 * 1024)).toFixed(2)} GiB`
}

function describeError(reason: unknown, fallback: string): string {
  if (reason instanceof TrainingApiError) {
    const request = reason.requestId ? ` · request ${reason.requestId}` : ''
    return `${reason.message}（${reason.code}${request}）`
  }
  return reason instanceof Error ? reason.message : fallback
}

function canDownloadArtifact(artifact: TrainingArtifact): boolean {
  return (
    ['remote_frozen', 'local_verified'].includes(artifact.state) &&
    ['gguf', 'json'].includes(artifact.format.toLowerCase())
  )
}

function isDirectoryArtifact(artifact: TrainingArtifact): boolean {
  return artifact.kind === 'adapter' || artifact.kind === 'merged_model'
}

function upsertExperiment(experiment: TrainingExperiment) {
  const index = experiments.value.findIndex((item) => item.id === experiment.id)
  if (index >= 0) experiments.value.splice(index, 1, experiment)
  else experiments.value.unshift(experiment)
  selectedExperimentId.value = experiment.id
}

function upsertArtifact(artifact: TrainingArtifact) {
  const index = runtime.value.artifacts.findIndex((item) => item.id === artifact.id)
  if (index >= 0) runtime.value.artifacts.splice(index, 1, artifact)
  else runtime.value.artifacts.unshift(artifact)
}

function upsertLocalSmoke(receipt: LocalGgufSmokeReceipt) {
  const index = runtime.value.local_gguf_smokes.findIndex((item) => item.id === receipt.id)
  if (index >= 0) runtime.value.local_gguf_smokes.splice(index, 1, receipt)
  else runtime.value.local_gguf_smokes.unshift(receipt)
}

function resetRuntime() {
  runtime.value = { attempts: [], artifacts: [], transfers: [], local_gguf_smokes: [] }
  selectedSmokeArtifactId.value = ''
  lastTask.value = null
  eventTaskId.value = ''
  eventProjection.value = null
  projectedEvents.value = []
}

function resetEventProjection(taskId = '') {
  eventTaskId.value = taskId
  eventProjection.value = null
  projectedEvents.value = []
}

async function refreshTaskEvents(attempt: TrainingPhaseAttempt) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const projection = await fetchTrainingRemoteTaskEvents(attempt.remote_task_id)
    if (
      eventTaskId.value !== projection.task_id ||
      (eventProjection.value && eventProjection.value.generation !== projection.generation)
    ) {
      projectedEvents.value = []
    }
    eventTaskId.value = projection.task_id
    eventProjection.value = projection
    projectedEvents.value.push(...projection.events)
    notice.value = projection.available
      ? `已读取日志 generation ${projection.generation} 到 byte offset ${projection.offset}。`
      : '远端结构化日志尚不可用。'
  } catch (reason) {
    error.value = describeError(reason, '刷新训练诊断日志失败')
  } finally {
    busy.value = false
  }
}

async function refreshExperimentAndRuntime(experimentId = selectedExperimentId.value) {
  if (!experimentId) {
    resetRuntime()
    return
  }
  const [experiment, summary] = await Promise.all([
    fetchTrainingExperiment(experimentId),
    fetchTrainingRuntime(experimentId),
  ])
  upsertExperiment(experiment)
  if (selectedExperimentId.value === experimentId) runtime.value = summary
}

async function loadWorkspace() {
  const profileId = selectedProfileId.value
  const version = ++loadVersion
  estimate.value = null
  error.value = ''
  notice.value = ''
  if (!profileId) {
    readiness.value = null
    datasets.value = []
    experiments.value = []
    selectedDatasetId.value = ''
    selectedExperimentId.value = ''
    resetRuntime()
    return
  }
  busy.value = true
  try {
    const [nextReadiness, nextDatasets, nextExperiments, nextTemplates] = await Promise.all([
      fetchTrainingReadiness(profileId),
      fetchTrainingDatasets(),
      fetchTrainingExperiments(),
      fetchTrainingTemplates(),
    ])
    if (version !== loadVersion || profileId !== selectedProfileId.value) return
    readiness.value = nextReadiness
    datasets.value = nextDatasets
    experiments.value = nextExperiments.filter((experiment) => experiment.profile_id === profileId)
    templates.value = nextTemplates.templates
    if (!datasets.value.some((dataset) => dataset.id === selectedDatasetId.value)) {
      selectedDatasetId.value = nextReadiness.dataset.value?.id ?? datasets.value[0]?.id ?? ''
    }
    if (!experiments.value.some((experiment) => experiment.id === selectedExperimentId.value)) {
      selectedExperimentId.value = experiments.value[0]?.id ?? ''
    }
    if (selectedExperimentId.value) await refreshExperimentAndRuntime(selectedExperimentId.value)
    else resetRuntime()
  } catch (reason) {
    if (version === loadVersion) {
      readiness.value = null
      datasets.value = []
      experiments.value = []
      resetRuntime()
      error.value = describeError(reason, '读取 QLoRA 真实准备状态失败')
    }
  } finally {
    if (version === loadVersion) busy.value = false
  }
}

function selectTemplate() {
  const template = templates.value.find((item) => item.id === selectedTemplateId.value)
  if (!template || currentExperiment.value) return
  spec.value = { ...template.spec, target_modules: [...template.spec.target_modules] }
  estimate.value = null
}

async function refreshEstimate() {
  if (!selectedProfileId.value || !selectedDatasetId.value || busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  estimate.value = null
  try {
    estimate.value = await estimateTraining({
      dataset_id: selectedDatasetId.value,
      profile_id: selectedProfileId.value,
      spec: spec.value,
      template_id: selectedTemplateId.value || null,
    })
    notice.value = estimate.value.ready
      ? '资源估算已绑定当前 Dataset、spec 与 training preflight。'
      : `资源估算未通过：${estimate.value.warnings.join(', ')}`
  } catch (reason) {
    estimate.value = null
    error.value = describeError(reason, '生成训练资源估算失败')
  } finally {
    busy.value = false
  }
}

async function selectExperiment() {
  if (!selectedExperimentId.value || busy.value) {
    if (!selectedExperimentId.value) resetRuntime()
    return
  }
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    await refreshExperimentAndRuntime()
  } catch (reason) {
    error.value = describeError(reason, '读取训练实验运行状态失败')
  } finally {
    busy.value = false
  }
}

async function createExperiment() {
  if (!canCreateExperiment.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const experiment = await createTrainingExperiment({
      dataset_id: selectedDatasetId.value,
      profile_id: selectedProfileId.value,
      spec: spec.value,
      template_id: selectedTemplateId.value || null,
    })
    upsertExperiment(experiment)
    estimate.value = experiment.estimate ?? null
    selectedDatasetId.value = experiment.dataset.id
    spec.value = { ...experiment.spec, target_modules: [...experiment.spec.target_modules] }
    datasets.value = await fetchTrainingDatasets()
    readiness.value = await fetchTrainingReadiness(selectedProfileId.value)
    await refreshExperimentAndRuntime(experiment.id)
    notice.value = '训练实验 draft 已建立；尚未冻结配置，也没有提交任何远端训练。'
  } catch (reason) {
    error.value = describeError(reason, '建立 QLoRA 训练实验失败')
  } finally {
    busy.value = false
  }
}

async function freezeExperiment() {
  const experiment = currentExperiment.value
  if (!experiment || !canFreeze.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    upsertExperiment(await freezeTrainingExperiment(experiment.id))
    await refreshExperimentAndRuntime(experiment.id)
    notice.value = '训练实验、LLaMA-Factory YAML 与命令收据已冻结；仍未提交远端 phase。'
  } catch (reason) {
    error.value = describeError(reason, '冻结训练实验失败')
  } finally {
    busy.value = false
  }
}

async function submitNextPhase() {
  const experiment = currentExperiment.value
  const phase = nextPhase.value
  if (!experiment || !phase || !canSubmitPhase.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    lastTask.value = await submitTrainingPhase(experiment.id, phase, {
      execution_mode: executionMode.value,
    })
    await refreshExperimentAndRuntime(experiment.id)
    notice.value =
      executionMode.value === 'automatic'
        ? `${phaseLabels[phase]} 已按 automatic 模式提交；后续阶段只能由服务端在每个成功收据后继续。`
        : `${phaseLabels[phase]} 已按 stepwise 模式提交；请对账后再决定下一阶段。`
  } catch (reason) {
    error.value = describeError(reason, '提交冻结训练阶段失败')
  } finally {
    busy.value = false
  }
}

async function resumeTraining() {
  const experiment = currentExperiment.value
  const attempt = resumableAttempt.value
  if (!experiment || !attempt || !canResume.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    lastTask.value = await submitTrainingPhase(experiment.id, 'train_qlora', {
      execution_mode: executionMode.value,
      resume_of_attempt_id: attempt.id,
    })
    await refreshExperimentAndRuntime(experiment.id)
    notice.value = '已按服务端确认的完整 checkpoint 提交续训；未暴露或伪造 checkpoint step/manifest 明细。'
  } catch (reason) {
    error.value = describeError(reason, '从完整 checkpoint 续训失败')
  } finally {
    busy.value = false
  }
}

async function reconcileTask(attempt: TrainingPhaseAttempt) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    lastTask.value = await fetchTrainingRemoteTask(attempt.remote_task_id)
    await refreshExperimentAndRuntime(attempt.experiment_id)
    notice.value = `已通过服务端对账任务 ${attempt.remote_task_id}。`
  } catch (reason) {
    error.value = describeError(reason, '远端训练任务对账失败')
  } finally {
    busy.value = false
  }
}

async function downloadArtifact(artifact: TrainingArtifact) {
  const experiment = currentExperiment.value
  if (!experiment || !canDownloadArtifact(artifact) || busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    upsertArtifact(await downloadTrainingArtifact(experiment.id, artifact.id))
    await refreshExperimentAndRuntime(experiment.id)
    notice.value = `已请求并校验下载 ${artifact.kind}；仅服务端写成 local_verified 才显示为本地验证完成。`
  } catch (reason) {
    error.value = describeError(reason, '下载冻结训练产物失败')
  } finally {
    busy.value = false
  }
}

async function pickLlamaCliExecutable() {
  if (busy.value) return
  const picker = window.pywebview?.api?.select_llama_cli_executable
  if (!picker) {
    notice.value = '当前不是桌面运行环境，请在路径框中手工输入 llama-cli.exe 的完整路径。'
    return
  }
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const selected = await picker()
    if (selected) llamaCliPath.value = selected
  } catch (reason) {
    error.value = describeError(reason, '选择 llama-cli.exe 失败')
  } finally {
    busy.value = false
  }
}

async function executeLocalGgufSmoke() {
  const experiment = currentExperiment.value
  const artifact = selectedSmokeArtifact.value
  const path = llamaCliPath.value.trim()
  if (!experiment || !artifact || !path || busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const receipt = await runLocalGgufSmoke(experiment.id, {
      artifact_id: artifact.id,
      llama_cli_path: path,
    })
    upsertLocalSmoke(receipt)
    await refreshExperimentAndRuntime(experiment.id)
    notice.value =
      receipt.state === 'succeeded'
        ? 'Windows 本机 llama-cli smoke 已通过；实验才可进入 local_verified。'
        : `Windows 本机 llama-cli smoke 未通过（exit ${receipt.exit_code}），请查看 stderr 收据。`
  } catch (reason) {
    error.value = describeError(reason, 'Windows 本机 llama-cli smoke 执行失败')
  } finally {
    busy.value = false
  }
}

function updatePrecision(mode: 'bf16' | 'fp16') {
  spec.value = { ...spec.value, bf16: mode === 'bf16', fp16: mode === 'fp16' }
  estimate.value = null
}

function parseTargetModules(value: string) {
  spec.value = {
    ...spec.value,
    target_modules: value
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean),
  }
  estimate.value = null
}

watch(
  () => props.profiles,
  (profiles) => {
    if (!profiles.some((profile) => profile.id === selectedProfileId.value)) {
      selectedProfileId.value = profiles[0]?.id ?? ''
    }
  },
  { immediate: true },
)

watch(selectedProfileId, () => void loadWorkspace(), { immediate: true })
watch(
  [spec, selectedDatasetId, selectedProfileId, selectedTemplateId],
  () => {
    if (!currentExperiment.value) estimate.value = null
  },
  { deep: true },
)
watch(selectedExperimentId, (id, previous) => {
  if (id && id !== previous) {
    resetEventProjection()
    void selectExperiment()
  }
})
watch(
  localSmokeArtifacts,
  (artifacts) => {
    if (!artifacts.some((artifact) => artifact.id === selectedSmokeArtifactId.value)) {
      selectedSmokeArtifactId.value = artifacts[0]?.id ?? ''
    }
  },
  { immediate: true },
)

defineExpose({ flushBeforeClose: () => !busy.value })
</script>

<template>
  <section class="qlora-section" aria-label="MF-0 QLoRA 训练工作台">
    <div class="section-heading">
      <div>
        <span class="eyebrow">FROZEN QLORA CONTROL</span>
        <h2>中文小说原子提取 QLoRA 工作台</h2>
      </div>
      <span class="truth-note">真实 API · 固定 LLaMA-Factory / 4-bit LoRA · 不接受任意命令或仓库输入</span>
    </div>

    <div class="qlora-toolbar">
      <label>
        AutoDL Profile
        <select v-model="selectedProfileId" :disabled="busy || !profiles.length">
          <option v-if="!profiles.length" value="">尚无可用 AutoDL Profile</option>
          <option v-for="profile in profiles" :key="profile.id" :value="profile.id">
            {{ profile.name }} · {{ profile.username }}@{{ profile.host }}:{{ profile.port }}
          </option>
        </select>
      </label>
      <label>
        已有训练实验
        <select v-model="selectedExperimentId" :disabled="busy || !experiments.length">
          <option v-if="!experiments.length" value="">尚无训练实验</option>
          <option v-for="experiment in experiments" :key="experiment.id" :value="experiment.id">
            {{ experiment.id }} · {{ experiment.state }}
          </option>
        </select>
      </label>
      <button type="button" class="qlora-secondary" :disabled="busy || !selectedProfileId" @click="loadWorkspace">
        {{ busy ? '正在读取…' : '刷新准备状态' }}
      </button>
    </div>

    <p v-if="error" class="qlora-message qlora-error" role="alert">{{ error }}</p>
    <p v-if="notice" class="qlora-message qlora-notice" role="status">{{ notice }}</p>
    <p v-if="!profiles.length" class="qlora-message qlora-caveat">
      请先在上方完成 AutoDL Profile、主机指纹确认、固定工具链 bootstrap 与 training preflight。
    </p>

    <template v-if="readiness">
      <div class="qlora-readiness" aria-label="QLoRA 准备门禁">
        <article v-for="gate in readinessRows" :key="gate.id" :data-state="gate.ready ? 'pass' : 'blocked'">
          <span>{{ gate.ready ? 'PASS' : 'BLOCKED' }}</span>
          <strong>{{ gate.label }}</strong>
        </article>
      </div>

      <article class="qlora-binding-card">
        <div>
          <span>SELECTED BASE</span>
          <strong>{{ readiness.selected_base.value?.repository ?? '尚未完成唯一基础模型选择' }}</strong>
          <code>{{ readiness.selected_base.value?.revision ?? '—' }}</code>
        </div>
        <div>
          <span>READY STATE</span>
          <strong>{{ readiness.ready ? '所有真实训练门禁已通过' : '仍有训练门禁未通过' }}</strong>
          <code>{{ selectedProfile?.id ?? '—' }}</code>
        </div>
      </article>

      <article class="qlora-panel">
        <header class="qlora-panel-heading">
          <span>01</span>
          <div>
            <strong>选择 MF-2 已发布 Training Dataset</strong>
            <small>训练只消费 Model Factory 本地发布并验证的不可变 Dataset；不接受任意 manifest 路径。</small>
          </div>
        </header>
        <div class="qlora-dataset-row">
          <label>
            MF-2 已发布 Dataset
            <select v-model="selectedDatasetId" :disabled="busy || !datasets.length">
              <option v-if="!datasets.length" value="">尚无已注册 Dataset</option>
              <option v-for="dataset in datasets" :key="dataset.id" :value="dataset.id">
                {{ dataset.id }} · {{ dataset.member_count }} samples · {{ dataset.state }}
              </option>
            </select>
          </label>
          <dl v-if="readiness.dataset.value">
            <div><dt>current</dt><dd>{{ readiness.dataset.value.id }}</dd></div>
            <div><dt>root</dt><dd><code>{{ shortHash(readiness.dataset.value.root_sha256) }}</code></dd></div>
          </dl>
        </div>
      </article>

      <article class="qlora-panel">
        <header class="qlora-panel-heading">
          <span>02</span>
          <div>
            <strong>受限 TrainingSpec 与 draft</strong>
            <small>固定引擎、LoRA 和 4-bit；基础仓库、revision、命令与 checkpoint 路径都由服务端冻结。</small>
          </div>
        </header>
        <div class="qlora-spec-grid" :aria-disabled="Boolean(currentExperiment)">
          <label>服务端训练模板
            <select
              v-model="selectedTemplateId"
              :disabled="busy || Boolean(currentExperiment)"
              @change="selectTemplate"
            >
              <option value="">自定义 expert spec</option>
              <option v-for="item in templates" :key="item.id" :value="item.id">
                {{ item.label }} · {{ item.description }}
              </option>
            </select>
          </label>
          <label>template
            <input v-model="spec.template" :disabled="busy || Boolean(currentExperiment)" maxlength="80" />
          </label>
          <label>cutoff_len
            <input v-model.number="spec.cutoff_len" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>learning_rate
            <input v-model="spec.learning_rate" :disabled="busy || Boolean(currentExperiment)" inputmode="decimal" />
          </label>
          <label>epochs
            <input v-model.number="spec.num_train_epochs" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>batch size
            <input v-model.number="spec.per_device_train_batch_size" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>gradient accumulation
            <input v-model.number="spec.gradient_accumulation_steps" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>seed
            <input v-model.number="spec.seed" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>LoRA rank
            <input v-model.number="spec.lora_rank" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>LoRA alpha
            <input v-model.number="spec.lora_alpha" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>LoRA dropout
            <input v-model="spec.lora_dropout" :disabled="busy || Boolean(currentExperiment)" inputmode="decimal" />
          </label>
          <label>target_modules（逗号分隔）
            <input :value="spec.target_modules.join(', ')" :disabled="busy || Boolean(currentExperiment)" @change="parseTargetModules(($event.target as HTMLInputElement).value)" />
          </label>
          <label>warmup_ratio
            <input v-model="spec.warmup_ratio" :disabled="busy || Boolean(currentExperiment)" inputmode="decimal" />
          </label>
          <label>logging_steps
            <input v-model.number="spec.logging_steps" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>save_steps
            <input v-model.number="spec.save_steps" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>save_total_limit
            <input v-model.number="spec.save_total_limit" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>world_size
            <input v-model.number="spec.world_size" :disabled="busy || Boolean(currentExperiment)" type="number" min="1" />
          </label>
          <label>deepspeed
            <input v-model="spec.deepspeed" :disabled="busy || Boolean(currentExperiment)" maxlength="80" />
          </label>
          <label class="qlora-check"><input v-model="spec.gradient_checkpointing" :disabled="busy || Boolean(currentExperiment)" type="checkbox" />gradient checkpointing</label>
          <fieldset :disabled="busy || Boolean(currentExperiment)">
            <legend>precision</legend>
            <label><input :checked="spec.bf16" type="radio" name="precision" @change="updatePrecision('bf16')" />bf16</label>
            <label><input :checked="spec.fp16" type="radio" name="precision" @change="updatePrecision('fp16')" />fp16</label>
          </fieldset>
        </div>
        <div class="qlora-fixed-contract">
          <span>固定契约</span><code>engine=llama_factory · finetuning_type=lora · quantization_bit=4</code>
        </div>
        <div class="qlora-estimate" aria-label="训练资源估算">
          <button
            type="button"
            class="qlora-secondary"
            :disabled="busy || Boolean(currentExperiment) || !readiness.ready"
            @click="refreshEstimate"
          >生成冻结输入估算</button>
          <dl v-if="estimate">
            <div><dt>GPU</dt><dd>{{ estimate.available.gpu_name }} · {{ formatBytes(estimate.available.vram_bytes) }}</dd></div>
            <div><dt>峰值显存</dt><dd>{{ formatBytes(estimate.estimated.peak_vram_bytes) }}</dd></div>
            <div><dt>峰值磁盘</dt><dd>{{ formatBytes(estimate.estimated.peak_disk_bytes) }}</dd></div>
            <div><dt>训练时间</dt><dd>约 {{ estimate.estimated.training_minutes }} 分钟</dd></div>
            <div><dt>费用</dt><dd>未知（未配置已验证小时费率）</dd></div>
          </dl>
          <small v-if="estimate">{{ estimate.disclaimer }}</small>
        </div>
        <div class="qlora-action-row">
          <div>
            <strong v-if="currentExperiment">{{ currentExperiment.state }} · {{ currentExperiment.id }}</strong>
            <strong v-else>尚未建立训练实验</strong>
            <small v-if="currentExperiment">spec {{ shortHash(currentExperiment.spec_sha256) }} · 创建后表单只显示服务端规范化 spec。</small>
            <small v-else>五个 readiness gate 与当前资源估算都通过后才可创建 draft。</small>
          </div>
          <button v-if="!currentExperiment" type="button" class="qlora-primary" :disabled="!canCreateExperiment" @click="createExperiment">
            创建 draft experiment
          </button>
          <button v-else-if="hasDraft" type="button" class="qlora-primary" :disabled="!canFreeze" @click="freezeExperiment">
            冻结 training experiment
          </button>
        </div>
      </article>

      <article v-if="currentExperiment" class="qlora-panel qlora-panel--runtime">
        <header class="qlora-panel-heading">
          <span>03</span>
          <div>
            <strong>冻结 phase、对账与产物</strong>
            <small>仅按固定顺序调用服务端；automatic 仍以远端 phase receipt 为准。</small>
          </div>
        </header>
        <div class="qlora-runtime-toolbar">
          <label>执行模式
            <select v-model="executionMode" :disabled="busy || !isFrozenOrBeyond">
              <option value="stepwise">stepwise · 每阶段显式提交</option>
              <option value="automatic">automatic · 服务端成功收据后继续</option>
            </select>
          </label>
          <div class="qlora-runtime-actions">
            <button v-if="nextPhase" type="button" class="qlora-primary" :disabled="!canSubmitPhase" @click="submitNextPhase">
              提交 {{ phaseLabels[nextPhase] }}
            </button>
            <button v-if="resumableAttempt" type="button" class="qlora-resume" :disabled="!canResume" @click="resumeTraining">
              从完整 checkpoint 续训
            </button>
            <button type="button" class="qlora-secondary" :disabled="busy" @click="selectExperiment">刷新 runtime</button>
          </div>
        </div>
        <p v-if="!isFrozenOrBeyond" class="qlora-message qlora-caveat">请先冻结 draft experiment，才允许提交任何远端 phase。</p>
        <p v-if="resumableAttempt" class="qlora-message qlora-resume-note">
          <strong>resume_available</strong> 表示服务端已经确认存在完整 checkpoint。当前 summary API 不返回 checkpoint step 或 manifest 明细，因此此处不会伪造具体 checkpoint 数据。
        </p>
        <p v-if="lastTask" class="qlora-last-task">最近远端任务：<code>{{ lastTask.id }}</code> · <strong>{{ lastTask.state }}</strong></p>

        <div class="qlora-phase-list" aria-label="固定 QLoRA phase 列表">
          <article v-for="phase in phaseOrder" :key="phase" :data-state="latestAttemptsByPhase.get(phase)?.task_state ?? 'planned'">
            <div>
              <span>{{ String(phaseOrder.indexOf(phase) + 1).padStart(2, '0') }}</span>
              <strong>{{ phaseLabels[phase] }}</strong>
              <code>{{ phase }}</code>
            </div>
            <template v-if="latestAttemptsByPhase.get(phase)">
              <em>{{ latestAttemptsByPhase.get(phase)!.task_state }}</em>
              <small>attempt {{ latestAttemptsByPhase.get(phase)!.attempt_no }} · {{ latestAttemptsByPhase.get(phase)!.execution_mode }}</small>
              <button
                v-if="['queued', 'submitting', 'running', 'remote_unknown'].includes(latestAttemptsByPhase.get(phase)!.task_state)"
                type="button"
                class="qlora-secondary"
                :disabled="busy"
                @click="reconcileTask(latestAttemptsByPhase.get(phase)!)"
              >刷新/对账</button>
              <button
                type="button"
                class="qlora-log-refresh"
                :disabled="busy"
                @click="refreshTaskEvents(latestAttemptsByPhase.get(phase)!)"
              >刷新诊断日志</button>
              <small v-if="latestAttemptsByPhase.get(phase)!.error_code">{{ latestAttemptsByPhase.get(phase)!.error_code }}</small>
            </template>
            <small v-else>尚未提交</small>
          </article>
        </div>

        <section v-if="eventProjection" class="qlora-event-projection" aria-label="训练诊断日志投影">
          <header>
            <div>
              <h3>训练诊断投影</h3>
              <small>仅供 UI 与诊断；日志、loss、step、VRAM 都不决定任务终态，终态只信 phase receipt + exit code。</small>
            </div>
            <code>generation {{ eventProjection.generation }} · offset {{ eventProjection.offset }}/{{ eventProjection.observed_size }}</code>
          </header>
          <dl>
            <div><dt>step</dt><dd>{{ eventProjection.projection.latest_step ?? '—' }}</dd></div>
            <div><dt>loss</dt><dd>{{ eventProjection.projection.latest_loss ?? '—' }}</dd></div>
            <div><dt>peak VRAM</dt><dd>{{ eventProjection.projection.peak_vram_bytes === null ? '—' : formatBytes(eventProjection.projection.peak_vram_bytes) }}</dd></div>
            <div><dt>读取位置</dt><dd>{{ eventProjection.eof ? '当前 EOF' : '存在 partial line / 后续数据' }}</dd></div>
          </dl>
          <p v-if="!projectedEvents.length" class="qlora-empty">本次尚无完整结构化 event。</p>
          <ol v-else class="qlora-event-lines">
            <li v-for="item in projectedEvents" :key="`${eventProjection.generation}-${item.sequence}`" :data-level="item.level">
              <code>#{{ item.sequence }} {{ item.stream ?? item.kind }}</code>
              <span>{{ item.message }}</span>
            </li>
          </ol>
        </section>

        <div class="qlora-artifact-grid">
          <section>
            <h3>冻结产物</h3>
            <p v-if="!runtime.artifacts.length" class="qlora-empty">尚无远端冻结产物。</p>
            <article v-for="artifact in runtime.artifacts" :key="artifact.id" class="qlora-artifact" :data-state="artifact.state">
              <div>
                <strong>{{ artifact.kind }} · {{ artifact.role }}</strong>
                <code>{{ shortHash(artifact.artifact_sha256) }}</code>
                <small>{{ artifact.format }} · {{ artifact.quantization ?? '未量化' }} · {{ formatBytes(artifact.size) }}</small>
              </div>
              <span>{{ artifact.state }}</span>
              <button
                v-if="canDownloadArtifact(artifact)"
                type="button"
                class="qlora-primary"
                :disabled="busy"
                @click="downloadArtifact(artifact)"
              >{{ artifact.state === 'local_verified' ? '重新校验/修复' : '下载并校验' }}</button>
              <small v-else-if="isDirectoryArtifact(artifact) && artifact.state === 'remote_frozen'" class="qlora-package-note">
                模型包阶段逐文件下载
              </small>
              <small v-else-if="artifact.state === 'local_verified'">本地文件已校验：{{ artifact.local_relpath ?? 'local_verified' }}</small>
              <small v-else>当前格式不支持单文件下载</small>
            </article>
          </section>
          <section>
            <h3>传输记录</h3>
            <p v-if="!runtime.transfers.length" class="qlora-empty">尚无下载传输记录。</p>
            <article v-for="transfer in runtime.transfers" :key="transfer.id" class="qlora-transfer">
              <strong>{{ transfer.state }}</strong>
              <code>{{ transfer.artifact_id }}</code>
              <small>{{ formatBytes(transfer.offset) }} · {{ transfer.error_code ?? transfer.finished_at ?? transfer.created_at }}</small>
            </article>
          </section>
        </div>
        <section class="qlora-local-smoke" aria-label="Windows 本机 GGUF smoke">
          <header>
            <div>
              <strong>Windows 本机 llama-cli smoke</strong>
              <small>独立验证已下载的 merged Q4_K_M；仅 SHA-256 下载成功不会把实验标成 local_verified。</small>
            </div>
            <span>{{ currentExperiment.state }}</span>
          </header>
          <div class="qlora-local-smoke-form">
            <label>
              merged Q4_K_M artifact
              <select v-model="selectedSmokeArtifactId" :disabled="busy || !localSmokeArtifacts.length">
                <option v-if="!localSmokeArtifacts.length" value="">等待符合条件的本地 GGUF</option>
                <option v-for="artifact in localSmokeArtifacts" :key="artifact.id" :value="artifact.id">
                  {{ artifact.id }} · {{ shortHash(artifact.artifact_sha256) }}
                </option>
              </select>
            </label>
            <label>
              llama-cli.exe 完整路径
              <input
                v-model="llamaCliPath"
                :disabled="busy"
                type="text"
                autocomplete="off"
                spellcheck="false"
                placeholder="C:\\tools\\llama.cpp\\llama-cli.exe"
              />
            </label>
            <button type="button" class="qlora-secondary" :disabled="busy" @click="pickLlamaCliExecutable">
              选择 llama-cli.exe
            </button>
            <button type="button" class="qlora-primary" :disabled="!canRunLocalSmoke" @click="executeLocalGgufSmoke">
              执行本机 smoke
            </button>
          </div>
          <p v-if="!localSmokeArtifacts.length" class="qlora-message qlora-caveat">
            入口只接受 <code>local_verified + gguf_q4_k_m + GGUF + Q4_K_M + merged</code>；adapter、merged HF、基础 GGUF 或远端未下载产物均不能执行。
          </p>
          <div v-if="runtime.local_gguf_smokes.length" class="qlora-smoke-history">
            <article v-for="receipt in runtime.local_gguf_smokes" :key="receipt.id" :data-state="receipt.state">
              <strong>{{ receipt.state }}</strong>
              <code>{{ receipt.id }} · model {{ shortHash(receipt.model_sha256) }}</code>
              <small>
                llama-cli {{ shortHash(receipt.llama_cli_sha256) }} · revision {{ receipt.llama_cpp_revision }} · exit {{ receipt.exit_code }}
              </small>
              <small>stdout {{ shortHash(receipt.stdout_sha256) }} · stderr {{ shortHash(receipt.stderr_sha256) }}</small>
              <small>attempt {{ receipt.attempt_no }} · tokens {{ receipt.token_count }} · receipt {{ shortHash(receipt.receipt_sha256) }}</small>
            </article>
          </div>
          <p v-else class="qlora-empty">尚无 Windows 本机 smoke 收据。</p>
        </section>
        <p class="qlora-message qlora-caveat">
          远端 <strong>gguf_smoke</strong> 与 Windows 本机 <strong>llama-cli smoke</strong> 是两个独立门禁；任何一个都不等于最终推荐或最终评测已经完成。真实 AutoDL 尚未验证时，界面只展示服务端返回状态，不会宣称训练、推荐或评测完成。
        </p>
      </article>
    </template>
  </section>
</template>

<style scoped>
.qlora-section { margin-top: 2.5rem; }
.qlora-toolbar, .qlora-dataset-row, .qlora-runtime-toolbar { display: grid; gap: .8rem; padding: 1rem; border: 1px solid #c8cec8; background: #f7f6f1; }
.qlora-toolbar { grid-template-columns: minmax(16rem, 1fr) minmax(19rem, 1fr) auto; align-items: end; }
.qlora-dataset-row { grid-template-columns: minmax(16rem, 1fr) minmax(0, 1fr); border: 0; }
.qlora-runtime-toolbar { grid-template-columns: minmax(15rem, .75fr) minmax(0, 1fr); align-items: end; border: 0; border-bottom: 1px solid #d5dad5; }
.qlora-toolbar label, .qlora-dataset-row label, .qlora-runtime-toolbar label, .qlora-spec-grid > label { display: grid; gap: .35rem; color: #65736e; font-size: .75rem; }
.qlora-toolbar select, .qlora-dataset-row select, .qlora-runtime-toolbar select, .qlora-spec-grid input { width: 100%; min-height: 2.65rem; padding: .55rem .65rem; border: 1px solid #adb8b2; background: #fff; color: #203a33; font: inherit; }
.qlora-primary, .qlora-secondary, .qlora-resume { min-height: 2.65rem; padding: 0 1rem; border: 1px solid #0f766e; font: inherit; cursor: pointer; }
.qlora-primary { color: #fff; background: #0f766e; }
.qlora-secondary { color: #27443c; background: transparent; }
.qlora-resume { color: #6d431e; border-color: #bc7e37; background: #f5ead5; }
.qlora-primary:disabled, .qlora-secondary:disabled, .qlora-resume:disabled { opacity: .5; cursor: not-allowed; }
.qlora-message { margin: 1rem 0 0; padding: .85rem 1rem; overflow-wrap: anywhere; line-height: 1.55; }
.qlora-error { border-left: .25rem solid #b45b4c; color: #713f36; background: #f5e6e1; }
.qlora-notice { border-left: .25rem solid #3f9d83; color: #285f51; background: #e4f1ec; }
.qlora-caveat, .qlora-resume-note { border-left: .25rem solid #d59b55; color: #6c5234; background: #f4eadb; }
.qlora-readiness { margin-top: 1rem; display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); border: 1px solid #c8cec8; background: #f7f6f1; }
.qlora-readiness article { min-width: 0; min-height: 5.4rem; padding: .8rem; border-right: 1px solid #d4d9d5; display: grid; gap: .3rem; align-content: center; }
.qlora-readiness article:last-child { border-right: 0; }
.qlora-readiness span { color: #7e5638; font: 700 .62rem Consolas, monospace; }
.qlora-readiness [data-state='pass'] span { color: #0f766e; }
.qlora-readiness strong { color: #42514c; font-size: .76rem; line-height: 1.4; }
.qlora-binding-card { padding: 1rem; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); border: 1px solid #c8cec8; border-top: 0; background: #eef0eb; }
.qlora-binding-card > div { min-width: 0; display: grid; gap: .35rem; }
.qlora-binding-card > div + div { padding-left: 1rem; border-left: 1px solid #ccd3ce; }
.qlora-binding-card span, .qlora-panel-heading > span { color: #0f766e; font: 700 .66rem Consolas, monospace; letter-spacing: .08em; }
.qlora-binding-card strong, .qlora-binding-card code { overflow-wrap: anywhere; }
.qlora-binding-card code { color: #52645e; font-size: .7rem; }
.qlora-panel { margin-top: 1rem; border: 1px solid #c8cec8; background: #f7f6f1; }
.qlora-panel-heading { min-height: 4.4rem; padding: 1rem; border-bottom: 1px solid #d5dad5; display: flex; align-items: center; gap: .8rem; }
.qlora-panel-heading > span { width: 2rem; height: 2rem; border: 1px solid #62a49b; display: grid; place-items: center; }
.qlora-panel-heading > div { display: grid; gap: .25rem; }
.qlora-panel-heading strong { color: #1d302b; font-family: Georgia, 'Songti SC', serif; }
.qlora-panel-heading small { color: #7b8682; }
.qlora-dataset-row dl { margin: 0; padding: .4rem 0; display: grid; gap: .4rem; }
.qlora-dataset-row dl div { display: grid; grid-template-columns: 4.7rem minmax(0, 1fr); gap: .5rem; }
.qlora-dataset-row dt { color: #7a8581; font-size: .72rem; }
.qlora-dataset-row dd { margin: 0; color: #3f554e; font-size: .75rem; overflow-wrap: anywhere; }
.qlora-spec-grid { padding: 1rem; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .75rem; }
.qlora-spec-grid > label:nth-child(11) { grid-column: span 2; }
.qlora-check { display: flex !important; align-items: center; gap: .5rem; }
.qlora-check input { width: auto; min-height: 1rem; padding: 0; }
.qlora-spec-grid fieldset { min-height: 2.65rem; margin: 0; border: 1px solid #c6cec9; display: flex; align-items: center; gap: .75rem; color: #65736e; font-size: .75rem; }
.qlora-spec-grid fieldset label { display: flex; align-items: center; gap: .3rem; }
.qlora-spec-grid fieldset input { width: auto; min-height: 1rem; padding: 0; }
.qlora-fixed-contract { margin: 0 1rem; padding: .75rem; border-left: .25rem solid #547a70; color: #3d5a52; background: #e8eeeb; display: grid; gap: .25rem; }
.qlora-fixed-contract span { font: 700 .65rem Consolas, monospace; }
.qlora-fixed-contract code { font-size: .72rem; overflow-wrap: anywhere; }
.qlora-action-row { min-height: 5.2rem; padding: 1rem; display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
.qlora-action-row > div { min-width: 0; display: grid; gap: .3rem; }
.qlora-action-row small { color: #71807b; font-size: .76rem; overflow-wrap: anywhere; }
.qlora-runtime-actions { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: .6rem; }
.qlora-event-projection { margin: 1rem; padding: 1rem; border: 1px solid #b8c4bd; background: #f4f7f4; display: grid; gap: .8rem; }
.qlora-event-projection header { display: flex; justify-content: space-between; gap: 1rem; align-items: start; }
.qlora-event-projection h3 { margin: 0; }
.qlora-event-projection small { display: block; max-width: 58rem; margin-top: .25rem; color: #68766f; }
.qlora-event-projection dl { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .6rem; margin: 0; }
.qlora-event-projection dl > div { padding: .65rem; background: #fff; border: 1px solid #d4dbd6; }
.qlora-event-projection dt { color: #68766f; font-size: .75rem; }
.qlora-event-projection dd { margin: .2rem 0 0; font-weight: 700; }
.qlora-event-lines { max-height: 18rem; overflow: auto; margin: 0; padding: .75rem 1rem .75rem 2.5rem; background: #18231f; color: #dce7df; font-family: ui-monospace, monospace; }
.qlora-event-lines li { margin: .25rem 0; }
.qlora-event-lines code { color: #9bc4af; margin-right: .7rem; }
.qlora-event-lines li[data-level="error"] { color: #ffb8b8; }
.qlora-last-task { margin: 1rem 1rem 0; color: #52645e; font-size: .76rem; overflow-wrap: anywhere; }
.qlora-phase-list { margin: 1rem; border-top: 1px solid #ced4cf; }
.qlora-phase-list > article { min-height: 4.5rem; padding: .75rem 0; border-bottom: 1px solid #d5dad6; display: grid; grid-template-columns: minmax(18rem, 1fr) 8.5rem minmax(10rem, 1fr) auto; align-items: center; gap: .75rem; }
.qlora-phase-list > article > div { min-width: 0; display: grid; grid-template-columns: 2rem minmax(0, 1fr); gap: .15rem .55rem; align-items: center; }
.qlora-phase-list > article > div span { grid-row: span 2; color: #0f766e; font: 700 .7rem Consolas, monospace; }
.qlora-phase-list > article > div strong { color: #304941; font-size: .82rem; }
.qlora-phase-list > article > div code { grid-column: 2; color: #6b7a75; font-size: .66rem; overflow-wrap: anywhere; }
.qlora-phase-list em { width: max-content; max-width: 100%; padding: .27rem .4rem; color: #6e5a3e; background: #f4eadb; font: normal .64rem Consolas, monospace; overflow-wrap: anywhere; }
.qlora-phase-list [data-state='succeeded'] em { color: #1f604f; background: #e4f1ec; }
.qlora-phase-list [data-state='failed'] em, .qlora-phase-list [data-state='remote_lost'] em { color: #7b3f35; background: #f5e6e1; }
.qlora-phase-list small { color: #71807b; font-size: .72rem; overflow-wrap: anywhere; }
.qlora-artifact-grid { margin: 1rem; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem; }
.qlora-artifact-grid section { border: 1px solid #ccd3ce; }
.qlora-artifact-grid h3 { margin: 0; padding: .8rem 1rem; color: #29463e; font: 600 1rem Georgia, 'Songti SC', serif; border-bottom: 1px solid #d3d9d4; background: #eef0eb; }
.qlora-empty { margin: 0; padding: 1rem; color: #77827e; font-size: .8rem; }
.qlora-artifact, .qlora-transfer { min-width: 0; padding: .85rem 1rem; border-bottom: 1px solid #d8ddd8; display: grid; gap: .35rem; }
.qlora-artifact { grid-template-columns: minmax(0, 1fr) auto; align-items: center; }
.qlora-artifact > div { min-width: 0; display: grid; gap: .28rem; }
.qlora-artifact strong { color: #304941; font-size: .8rem; }
.qlora-artifact code, .qlora-transfer code { color: #546861; font-size: .67rem; overflow-wrap: anywhere; }
.qlora-artifact small, .qlora-transfer small { color: #71807b; font-size: .7rem; overflow-wrap: anywhere; }
.qlora-artifact > span { color: #7b5c38; font: .65rem Consolas, monospace; }
.qlora-artifact[data-state='local_verified'] > span { color: #1f604f; }
.qlora-artifact .qlora-primary { grid-column: 2; }
.qlora-package-note { max-width: 9.5rem; color: #6c5234 !important; text-align: right; }
.qlora-transfer strong { color: #38584e; font: 700 .68rem Consolas, monospace; }
.qlora-local-smoke { margin: 1rem; border: 1px solid #bfcac4; background: #f1f4f0; }
.qlora-local-smoke > header { min-height: 4.2rem; padding: .85rem 1rem; border-bottom: 1px solid #ccd5d0; display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
.qlora-local-smoke > header > div { min-width: 0; display: grid; gap: .25rem; }
.qlora-local-smoke > header strong { color: #29463e; font-family: Georgia, 'Songti SC', serif; }
.qlora-local-smoke > header small { color: #71807b; line-height: 1.4; }
.qlora-local-smoke > header > span { color: #0f766e; font: 700 .66rem Consolas, monospace; }
.qlora-local-smoke-form { padding: 1rem; display: grid; grid-template-columns: minmax(14rem, .8fr) minmax(18rem, 1.2fr) auto auto; align-items: end; gap: .75rem; }
.qlora-local-smoke-form label { display: grid; gap: .35rem; color: #65736e; font-size: .75rem; }
.qlora-local-smoke-form select, .qlora-local-smoke-form input { width: 100%; min-height: 2.65rem; padding: .55rem .65rem; border: 1px solid #adb8b2; background: #fff; color: #203a33; font: inherit; }
.qlora-local-smoke > .qlora-message { margin: 0 1rem 1rem; }
.qlora-smoke-history { border-top: 1px solid #ccd5d0; }
.qlora-smoke-history article { padding: .8rem 1rem; border-bottom: 1px solid #d6ddd9; display: grid; gap: .3rem; }
.qlora-smoke-history strong { width: max-content; padding: .2rem .35rem; color: #7b3f35; background: #f5e6e1; font: 700 .65rem Consolas, monospace; }
.qlora-smoke-history [data-state='succeeded'] strong { color: #1f604f; background: #e4f1ec; }
.qlora-smoke-history code, .qlora-smoke-history small { color: #63756f; font-size: .7rem; overflow-wrap: anywhere; }
.qlora-local-smoke > .qlora-empty { border-top: 1px solid #ccd5d0; }
.qlora-panel--runtime > .qlora-caveat, .qlora-panel--runtime > .qlora-resume-note { margin: 1rem; }
@media (max-width: 1100px) {
  .qlora-readiness { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .qlora-spec-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .qlora-phase-list > article { grid-template-columns: minmax(14rem, 1fr) 8rem minmax(0, 1fr); }
  .qlora-phase-list > article > button { grid-column: 3; justify-self: start; }
  .qlora-local-smoke-form { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 980px) {
  .qlora-toolbar, .qlora-dataset-row, .qlora-runtime-toolbar, .qlora-binding-card, .qlora-readiness, .qlora-spec-grid, .qlora-artifact-grid, .qlora-local-smoke-form, .qlora-event-projection dl { grid-template-columns: 1fr; }
  .qlora-binding-card > div + div { padding: 1rem 0 0; border-left: 0; border-top: 1px solid #ccd3ce; }
  .qlora-readiness article { border-right: 0; border-bottom: 1px solid #d4d9d5; }
  .qlora-spec-grid > label:nth-child(11) { grid-column: auto; }
  .qlora-action-row { align-items: stretch; flex-direction: column; }
  .qlora-runtime-actions { justify-content: stretch; }
  .qlora-runtime-actions button { flex: 1 1 12rem; }
  .qlora-phase-list > article { grid-template-columns: 1fr; gap: .45rem; }
  .qlora-phase-list > article > button { grid-column: auto; }
  .qlora-artifact { grid-template-columns: 1fr; }
  .qlora-artifact .qlora-primary { grid-column: auto; }
  .qlora-package-note { max-width: none; text-align: left; }
}
</style>
