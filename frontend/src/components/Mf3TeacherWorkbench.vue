<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'

import { fetchPartitionPlans, type Mf1PartitionPlan } from '@/api/partitions'
import {
  addTeacherRoleBinding,
  confirmDistillationAttemptFailed,
  createDistillationBatch,
  createTeacherProfile,
  createTeacherProvider,
  discoverTeacherModels,
  fetchAtomAttemptCandidateIds,
  fetchDistillationBatch,
  fetchDistillationBatches,
  fetchReviewQueue,
  fetchTeacherProfiles,
  fetchTeacherProviders,
  generateDistillationChunk,
  reconcileDistillationBatch,
  retryCrossReviewUnit,
  runCrossReview,
  transitionDistillationBatch,
  type Mf3BatchAction,
  type Mf3BatchPurpose,
  type Mf3DistillationBatch,
  type Mf3CrossReviewState,
  type Mf3CrossReviewUnit,
  type Mf3ModelSnapshot,
  type Mf3ProviderKind,
  type Mf3ProviderProfile,
  type Mf3TeacherProfile,
  type Mf3TeacherRole,
  type Mf3Risk,
  type Mf3ReviewQueue,
} from '@/api/teachers'

const props = defineProps<{ projectId: string }>()
const emit = defineEmits<{ 'open-candidate': [candidateId: string] }>()

const requiredRoles: Array<{ value: Mf3TeacherRole; label: string }> = [
  { value: 'candidate_generator', label: '候选生成' },
  { value: 'quote_verifier', label: '逐字原文复核' },
  { value: 'classification_reviewer', label: '分类复核' },
  { value: 'final_judge', label: '最终裁决' },
]
const optionalRoles: Array<{ value: Mf3TeacherRole; label: string }> = [
  { value: 'difficult_sample_generator', label: '困难样本生成（可选）' },
]
const roles = [...requiredRoles, ...optionalRoles]

const providers = ref<Mf3ProviderProfile[]>([])
const teachers = ref<Mf3TeacherProfile[]>([])
const plans = ref<Mf1PartitionPlan[]>([])
const batches = ref<Mf3DistillationBatch[]>([])
const selectedProviderId = ref('')
const selectedBatchId = ref('')
const snapshot = ref<Mf3ModelSnapshot | null>(null)
const selectedModel = ref('')
const busy = ref(false)
const error = ref('')
const notice = ref('')
const providerDirty = ref(false)
const teacherDirty = ref(false)
const batchDirty = ref(false)
const roleDirty = ref(false)
const generateDirty = ref(false)
const reviewDirty = ref(false)
const reviewQueue = ref<Mf3ReviewQueue>({
  items: [],
  summary: { total: 0, low: 0, medium: 0, high: 0, ready_for_human: 0, failed: 0, pending: 0 },
})
const actingReviewUnitId = ref('')
const resolvingAttemptId = ref('')
const confirmedFailureReason = '用户核对后确认该远端请求未成功'

const providerForm = reactive({
  name: '',
  kind: 'openai_compatible' as Mf3ProviderKind,
  deployment: 'remote' as 'local' | 'remote' | 'autodl',
  base_url: '',
  api_key: '',
})
const teacherForm = reactive({
  model_family: '',
  model_revision: 'snapshot-resolved',
  temperature: 0.1,
  max_output_tokens: 4096,
})
const batchForm = reactive({
  partition_plan_id: '',
  purpose: 'train_candidate' as Mf3BatchPurpose,
  max_calls: 100,
  max_input_tokens: 1_000_000,
  max_output_tokens: 500_000,
  max_cost_micros: 0,
  budget_currency: 'CNY',
  input_cost_micros_per_million: 0,
  output_cost_micros_per_million: 0,
  max_attempts_per_cell: 2,
})
const roleForm = reactive({
  teacher_profile_id: '',
  role: 'candidate_generator' as Mf3TeacherRole,
  ordinal: 1,
})
const generateForm = reactive({ chunk_id: '', role_binding_id: '' })
const reviewForm = reactive({ candidate_id: '' })
const reviewFilters = reactive({
  risk: '' as Mf3Risk | '',
  state: '' as Mf3CrossReviewState | '',
  disagreement: '' as '' | 'true' | 'false',
})

const selectedProvider = computed(
  () => providers.value.find((provider) => provider.id === selectedProviderId.value) ?? null,
)
const selectedBatch = computed(
  () => batches.value.find((batch) => batch.id === selectedBatchId.value) ?? null,
)
const frozenPlans = computed(() => plans.value.filter((plan) => plan.state === 'frozen'))
const generatorRoles = new Set<Mf3TeacherRole>([
  'candidate_generator',
  'difficult_sample_generator',
])
const generatorBindings = computed(() => {
  const batch = selectedBatch.value
  if (!batch) return []
  const eligible = batch.role_bindings.filter((binding) => generatorRoles.has(binding.role))
  if (!batch.worklist.length) return eligible
  const frozenBindingIds = new Set(batch.worklist.map((item) => item.generator_role_binding_id))
  return eligible.filter((binding) => frozenBindingIds.has(binding.id))
})
const generatorWorkItems = computed(() => {
  const batch = selectedBatch.value
  if (!batch || !generateForm.role_binding_id) return []
  return batch.worklist.filter(
    (item) => item.generator_role_binding_id === generateForm.role_binding_id,
  )
})
const dirty = computed(
  () => providerDirty.value || teacherDirty.value || batchDirty.value || roleDirty.value || generateDirty.value || reviewDirty.value,
)
const canCreateTeacher = computed(
  () => Boolean(snapshot.value && selectedModel.value && teacherForm.model_family.trim()),
)
const canFreeze = computed(() => requiredRoles.every(({ value }) =>
  selectedBatch.value?.role_bindings.some((binding) => binding.role === value && Boolean(binding.required)),
  ) && hasDistinctReviewerFamily.value)
const hasDistinctReviewerFamily = computed(() => {
  const batch = selectedBatch.value
  if (!batch) return false
  const generatorFamilies = new Set(batch.role_bindings
    .filter((binding) => binding.role === 'candidate_generator')
    .map((binding) => teachers.value.find((teacher) => teacher.id === binding.teacher_profile_id)?.model_family)
    .filter((family): family is string => Boolean(family)))
  return batch.role_bindings
    .filter((binding) => ['quote_verifier', 'classification_reviewer', 'final_judge'].includes(binding.role))
    .some((binding) => {
      const family = teachers.value.find((teacher) => teacher.id === binding.teacher_profile_id)?.model_family
      return Boolean(family && !generatorFamilies.has(family))
    })
})
const terminalExplanation = computed(() => {
  const state = selectedBatch.value?.state
  if (!state) return ''
  const messages: Partial<Record<Mf3DistillationBatch['state'], string>> = {
    completed: '机器复核已完成；候选已进入人工队列，不代表人工批准。',
    completed_with_errors: '部分复核失败；成功项仍可人工审核，失败项可重试，不代表人工批准。',
    budget_exhausted: '预算已耗尽；禁止新增模型调用，已产生的候选和复核收据仍保留，不代表人工批准。',
    failed: '批次失败；当前结果只读保留，不代表人工批准。',
    cancelled: '批次已取消；当前结果只读保留，不代表人工批准。',
  }
  return messages[state] ?? ''
})

function flushBeforeClose(): boolean {
  return !busy.value && !dirty.value
}

defineExpose({ flushBeforeClose })

function roleLabel(role: Mf3TeacherRole): string {
  return roles.find((item) => item.value === role)?.label ?? role
}

function teacherLabel(teacherId: string): string {
  const teacher = teachers.value.find((item) => item.id === teacherId)
  return teacher ? `${teacher.resolved_model} · ${teacher.model_family}` : teacherId
}

function generatorBindingLabel(binding: Mf3DistillationBatch['role_bindings'][number]): string {
  return `${roleLabel(binding.role)} · ${teacherLabel(binding.teacher_profile_id)} · #${binding.ordinal}`
}

function riskLabel(risk: Mf3Risk | null): string {
  return risk ? { low: '低风险', medium: '中风险', high: '高风险' }[risk] : '风险待计算'
}

function reviewStateLabel(state: Mf3CrossReviewState): string {
  return {
    awaiting_primary: '等待生成候选',
    deterministic_checked: '确定性检查完成',
    awaiting_quote_review: '等待逐字复核',
    awaiting_classification_review: '等待分类复核',
    awaiting_judge: '等待 Judge-C',
    risk_scored: '风险已计算',
    ready_for_human: '等待人工审核',
    cancelled: '已取消',
    failed: '复核失败',
  }[state]
}

function hasOutcomeUnknown(unit: Mf3CrossReviewUnit): boolean {
  return unit.reviewer_attempts.some((attempt) => attempt.state === 'outcome_unknown')
}

function hasJudgeReceipt(unit: Mf3CrossReviewUnit): boolean {
  return unit.review_receipts.some((receipt) => receipt.role === 'final_judge')
}

function shortHash(value?: string | null): string {
  return value ? `${value.slice(0, 12)}…` : '—'
}

function describeError(reason: unknown, fallback: string): string {
  return reason instanceof Error ? reason.message : fallback
}

async function run<T>(action: () => Promise<T>, fallback: string): Promise<T | null> {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    return await action()
  } catch (reason) {
    error.value = describeError(reason, fallback)
    return null
  } finally {
    busy.value = false
  }
}

async function refreshGlobal(): Promise<void> {
  const result = await run(
    () => Promise.all([fetchTeacherProviders(), fetchTeacherProfiles()]),
    '读取 Provider 与教师配置失败',
  )
  if (!result) return
  providers.value = result[0]
  teachers.value = result[1]
  if (!selectedProviderId.value && providers.value[0]) selectedProviderId.value = providers.value[0].id
}

async function refreshProject(): Promise<void> {
  if (!props.projectId) {
    plans.value = []
    batches.value = []
    selectedBatchId.value = ''
    return
  }
  const result = await run(
    () => Promise.all([fetchPartitionPlans(props.projectId), fetchDistillationBatches(props.projectId)]),
    '读取项目蒸馏批次失败',
  )
  if (!result) return
  plans.value = result[0]
  batches.value = result[1]
  if (!batchForm.partition_plan_id && frozenPlans.value[0]) {
    batchForm.partition_plan_id = frozenPlans.value[0].id
  }
  if (!batches.value.some((batch) => batch.id === selectedBatchId.value)) {
    selectedBatchId.value = batches.value[0]?.id ?? ''
  }
}

async function refreshReviewQueue(): Promise<void> {
  if (!selectedBatchId.value) {
    reviewQueue.value = {
      items: [],
      summary: { total: 0, low: 0, medium: 0, high: 0, ready_for_human: 0, failed: 0, pending: 0 },
    }
    return
  }
  const loaded = await run(
    () => fetchReviewQueue(selectedBatchId.value, {
      risk: reviewFilters.risk || undefined,
      state: reviewFilters.state || undefined,
      disagreement: reviewFilters.disagreement === ''
        ? undefined
        : reviewFilters.disagreement === 'true',
    }),
    '读取交叉复核风险队列失败',
  )
  if (loaded) reviewQueue.value = loaded
}

async function submitProvider(): Promise<void> {
  const created = await run(
    () => createTeacherProvider({
      name: providerForm.name.trim(),
      kind: providerForm.kind,
      deployment: providerForm.deployment,
      base_url: providerForm.base_url.trim() || undefined,
      api_key: providerForm.api_key || undefined,
    }),
    '保存 Provider 失败',
  )
  if (!created) return
  // Secret is write-only in the UI.  The response contract exposes only has_credential.
  providerForm.api_key = ''
  providerForm.name = ''
  providerDirty.value = false
  providers.value = [...providers.value, created]
  selectedProviderId.value = created.id
  snapshot.value = null
  selectedModel.value = ''
  notice.value = 'Provider 已保存；API Key 不会在界面或响应中回显。请刷新模型目录。'
}

async function refreshModels(): Promise<void> {
  if (!selectedProviderId.value) return
  const loaded = await run(
    () => discoverTeacherModels(selectedProviderId.value),
    '刷新模型目录失败',
  )
  if (!loaded) return
  snapshot.value = loaded
  selectedModel.value = loaded.models[0] ?? ''
  notice.value = `模型目录已冻结为快照，共 ${loaded.models.length} 个模型。`
}

async function submitTeacher(): Promise<void> {
  if (!snapshot.value || !selectedModel.value) return
  const created = await run(
    () => createTeacherProfile({
      provider_profile_id: snapshot.value!.provider_profile_id,
      model_snapshot_id: snapshot.value!.id,
      requested_model: selectedModel.value,
      model_revision: teacherForm.model_revision.trim() || 'snapshot-resolved',
      model_family: teacherForm.model_family.trim(),
      temperature: teacherForm.temperature,
      max_output_tokens: teacherForm.max_output_tokens,
    }),
    '创建 Teacher profile 失败',
  )
  if (!created) return
  teachers.value = [...teachers.value, created]
  roleForm.teacher_profile_id ||= created.id
  teacherForm.model_family = ''
  teacherDirty.value = false
  notice.value = 'Teacher profile 已绑定冻结模型快照。'
}

async function submitBatch(): Promise<void> {
  if (!props.projectId) return
  const created = await run(
    () => createDistillationBatch(props.projectId, { ...batchForm }),
    '创建蒸馏批次失败',
  )
  if (!created) return
  batches.value = [created, ...batches.value]
  selectedBatchId.value = created.id
  batchDirty.value = false
  notice.value = '草稿批次已创建；请补全四个必需角色。'
}

async function submitRole(): Promise<void> {
  const batch = selectedBatch.value
  if (!batch) return
  const created = await run(
    () => addTeacherRoleBinding(batch.id, {
      teacher_profile_id: roleForm.teacher_profile_id,
      role: roleForm.role,
      ordinal: roleForm.ordinal,
      required: true,
    }),
    '绑定教师角色失败',
  )
  if (!created) return
  batch.role_bindings.push(created)
  roleDirty.value = false
  notice.value = `${roleLabel(created.role)}已绑定。`
}

async function transition(action: Mf3BatchAction): Promise<void> {
  const batch = selectedBatch.value
  if (!batch) return
  const changed = await run(
    () => transitionDistillationBatch(batch.id, batch.revision, action),
    '切换批次状态失败',
  )
  if (!changed) return
  batches.value = batches.value.map((item) => item.id === changed.id ? changed : item)
  notice.value = `批次状态已变更为 ${changed.state}。`
}

async function refreshBatch(): Promise<void> {
  if (!selectedBatchId.value) return
  const loaded = await run(() => fetchDistillationBatch(selectedBatchId.value), '刷新批次失败')
  if (!loaded) return
  batches.value = batches.value.map((item) => item.id === loaded.id ? loaded : item)
  await refreshReviewQueue()
}

async function generateChunk(): Promise<void> {
  const batch = selectedBatch.value
  if (!batch) return
  const attempt = await run(
    () => generateDistillationChunk(batch.id, {
      chunk_id: generateForm.chunk_id.trim(),
      role_binding_id: generateForm.role_binding_id,
    }),
    '教师生成失败',
  )
  if (!attempt) return
  generateDirty.value = false
  await refreshBatch()
  notice.value = `教师 attempt 已完成：${attempt.state}`
}

async function startCrossReview(): Promise<void> {
  const batch = selectedBatch.value
  const candidateId = reviewForm.candidate_id.trim()
  if (!batch || !candidateId) return
  const unit = await run(
    () => runCrossReview(batch.id, {
      candidate_id: candidateId,
      request_id: `mf3-cross-review-${crypto.randomUUID()}`,
    }),
    '启动交叉复核失败',
  )
  if (!unit) return
  reviewForm.candidate_id = ''
  reviewDirty.value = false
  await refreshBatch()
  notice.value = `候选 ${unit.target_candidate_id} 的交叉复核已推进到 ${unit.state}。`
}

async function retryReview(unit: Mf3CrossReviewUnit): Promise<void> {
  if (unit.state !== 'failed' || hasOutcomeUnknown(unit)) return
  actingReviewUnitId.value = unit.id
  try {
    const retried = await run(
      () => retryCrossReviewUnit(unit.id, {
        request_id: `mf3-review-retry-${crypto.randomUUID()}`,
      }),
      '重试交叉复核失败',
    )
    if (!retried) return
    await refreshBatch()
    notice.value = `复核单元已创建新的 reviewer attempt，当前状态 ${retried.state}。`
  } finally {
    actingReviewUnitId.value = ''
  }
}

async function reconcileBatch(): Promise<void> {
  const batch = selectedBatch.value
  if (!batch) return
  const reconciled = await run(
    () => reconcileDistillationBatch(batch.id),
    '对账批次失败',
  )
  if (!reconciled) return
  batches.value = batches.value.map((item) => item.id === reconciled.id ? reconciled : item)
  await refreshReviewQueue()
  notice.value = '批次已完成对账；结果未知的 attempt 不会被静默重发。'
}

async function confirmAttemptFailed(attempt: Mf3DistillationBatch['attempts'][number]): Promise<void> {
  if (attempt.state !== 'outcome_unknown') return
  resolvingAttemptId.value = attempt.id
  try {
    const resolved = await run(
      () => confirmDistillationAttemptFailed(attempt.id, confirmedFailureReason),
      '确认远端请求失败状态失败',
    )
    if (!resolved) return
    await refreshBatch()
    notice.value = `Attempt ${attempt.id} 已确认失败，可以按相应流程创建新 attempt 重试。`
  } finally {
    resolvingAttemptId.value = ''
  }
}

async function openAttemptCandidate(atomAttemptId: string): Promise<void> {
  const candidateIds = await run(
    () => fetchAtomAttemptCandidateIds(atomAttemptId),
    '读取教师候选失败',
  )
  if (!candidateIds?.[0]) {
    if (candidateIds) error.value = '该 atom attempt 没有可跳转的候选。'
    return
  }
  emit('open-candidate', candidateIds[0])
}

watch(() => props.projectId, () => { void refreshProject() })
watch(selectedProviderId, () => {
  snapshot.value = null
  selectedModel.value = ''
})
watch(selectedBatchId, () => {
  const first = generatorBindings.value[0]
  generateForm.role_binding_id = first?.id ?? ''
  generateForm.chunk_id = generatorWorkItems.value[0]?.chunk_id ?? ''
  void refreshReviewQueue()
})
watch(generatorBindings, (bindings) => {
  if (!bindings.some((binding) => binding.id === generateForm.role_binding_id)) {
    generateForm.role_binding_id = bindings[0]?.id ?? ''
  }
}, { flush: 'sync' })
watch(() => generateForm.role_binding_id, () => {
  if (!generatorWorkItems.value.some((item) => item.chunk_id === generateForm.chunk_id)) {
    generateForm.chunk_id = generatorWorkItems.value[0]?.chunk_id ?? ''
  }
})
watch(
  () => [reviewFilters.risk, reviewFilters.state, reviewFilters.disagreement],
  () => { void refreshReviewQueue() },
)

onMounted(async () => {
  await refreshGlobal()
  await refreshProject()
})
</script>

<template>
  <section class="mf3-workbench" aria-label="MF-3 多教师蒸馏工作台">
    <header class="workbench-heading">
      <div><span>MF-3 · TEACHER DISTILLATION</span><h2>多教师配置、批次预算与生成收据</h2></div>
      <strong :data-busy="busy">{{ busy ? '处理中' : dirty ? '有未保存修改' : '可安全关闭' }}</strong>
    </header>
    <p class="truth-note">所有教师输出只生成待人工审核候选；模型共识与 validator 均不能批准 Gold。</p>
    <p v-if="error" class="error-banner" role="alert">{{ error }}</p>
    <p v-if="notice" class="notice-banner" role="status">{{ notice }}</p>
    <div v-if="!projectId" class="project-required" role="status">
      请先选择一个 Model Factory 项目，再配置分区绑定的蒸馏批次。Provider 与 Teacher profile 会保留在本机，可在项目选定后复用。
    </div>

    <div class="config-grid">
      <article class="panel provider-panel">
        <header><span>01</span><div><strong>Provider 与 API Key</strong><small>密钥写入后立即清空，只显示是否已保存</small></div></header>
        <div class="form-grid" @input="providerDirty = true" @change="providerDirty = true">
          <label>名称<input v-model="providerForm.name" :disabled="busy" placeholder="我的 DeepSeek" /></label>
          <label>类型<select v-model="providerForm.kind" :disabled="busy"><option value="openai">OpenAI</option><option value="deepseek">DeepSeek</option><option value="openai_compatible">OpenAI Compatible</option><option value="ollama">Ollama</option></select></label>
          <label>部署<select v-model="providerForm.deployment" :disabled="busy"><option value="remote">远程 API</option><option value="local">本机</option><option value="autodl">AutoDL</option></select></label>
          <label class="wide">Base URL<input v-model="providerForm.base_url" :disabled="busy" placeholder="可使用 Provider 默认地址" /></label>
          <label class="wide">API Key<input v-model="providerForm.api_key" type="password" autocomplete="new-password" :disabled="busy" placeholder="仅写入，不回显" /></label>
        </div>
        <button class="primary create-provider" type="button" :disabled="busy || !providerForm.name.trim() || (providerForm.kind !== 'ollama' && !providerForm.api_key)" @click="submitProvider">保存 Provider</button>
        <label>已有 Provider
          <select v-model="selectedProviderId" :disabled="busy">
            <option value="">请选择</option>
            <option v-for="provider in providers" :key="provider.id" :value="provider.id">{{ provider.name }} · {{ provider.has_credential ? '密钥已保存' : '无密钥' }}</option>
          </select>
        </label>
        <button class="secondary refresh-models" type="button" :disabled="busy || !selectedProvider" @click="refreshModels">刷新支持的模型</button>
        <code v-if="snapshot" class="receipt">snapshot {{ snapshot.id }} · raw {{ shortHash(snapshot.raw_sha256) }}</code>
      </article>

      <article class="panel teacher-panel">
        <header><span>02</span><div><strong>Teacher profile</strong><small>只能从刚刷新并冻结的模型目录中选择</small></div></header>
        <div class="form-grid" @input="teacherDirty = true" @change="teacherDirty = true">
          <label class="wide">模型
            <select v-model="selectedModel" :disabled="busy || !snapshot" aria-label="冻结目录模型">
              <option value="">{{ snapshot ? '请选择模型' : '请先刷新模型目录' }}</option>
              <option v-for="model in snapshot?.models ?? []" :key="model" :value="model">{{ model }}</option>
            </select>
          </label>
          <label>模型家族<input v-model="teacherForm.model_family" :disabled="busy" placeholder="例如 qwen / deepseek" /></label>
          <label>Revision<input v-model="teacherForm.model_revision" :disabled="busy" /></label>
          <label>Temperature<input v-model.number="teacherForm.temperature" type="number" min="0" max="2" step="0.1" :disabled="busy" /></label>
          <label>最大输出 tokens<input v-model.number="teacherForm.max_output_tokens" type="number" min="64" :disabled="busy" /></label>
        </div>
        <button class="primary create-teacher" type="button" :disabled="busy || !canCreateTeacher" @click="submitTeacher">创建 Teacher profile</button>
        <ul class="teacher-list"><li v-for="teacher in teachers" :key="teacher.id"><strong>{{ teacher.resolved_model }}</strong><span>{{ teacher.model_family }}</span><code>{{ shortHash(teacher.params_sha256) }}</code></li></ul>
      </article>
    </div>

    <article class="panel batch-panel" :class="{ disabled: !projectId }">
      <header><span>03</span><div><strong>创建分区绑定批次</strong><small>MF-3 只允许 train / validation 的冻结分区计划</small></div></header>
      <div class="batch-form" @input="batchDirty = true" @change="batchDirty = true">
        <label>冻结分区计划<select v-model="batchForm.partition_plan_id" :disabled="busy || !projectId"><option value="">请选择</option><option v-for="plan in frozenPlans" :key="plan.id" :value="plan.id">generation {{ plan.generation_no }} · {{ plan.id }}</option></select></label>
        <label>用途<select v-model="batchForm.purpose" :disabled="busy || !projectId"><option value="train_candidate">训练候选</option><option value="validation_candidate">验证候选</option></select></label>
        <label>调用上限<input v-model.number="batchForm.max_calls" type="number" min="1" :disabled="busy || !projectId" /></label>
        <label>输入 token 上限<input v-model.number="batchForm.max_input_tokens" type="number" min="1" :disabled="busy || !projectId" /></label>
        <label>输出 token 上限<input v-model.number="batchForm.max_output_tokens" type="number" min="1" :disabled="busy || !projectId" /></label>
        <label>费用上限（micros）<input v-model.number="batchForm.max_cost_micros" type="number" min="0" :disabled="busy || !projectId" /></label>
        <label>输入价/百万<input v-model.number="batchForm.input_cost_micros_per_million" type="number" min="0" :disabled="busy || !projectId" /></label>
        <label>输出价/百万<input v-model.number="batchForm.output_cost_micros_per_million" type="number" min="0" :disabled="busy || !projectId" /></label>
        <label>单格最大 attempts<input v-model.number="batchForm.max_attempts_per_cell" type="number" min="1" max="20" :disabled="busy || !projectId" /></label>
      </div>
      <button class="primary create-batch" type="button" :disabled="busy || !projectId || !batchForm.partition_plan_id" @click="submitBatch">创建草稿批次</button>
    </article>

    <article v-if="projectId" class="panel control-panel">
      <header><span>04</span><div><strong>角色矩阵、状态与预算</strong><small>四个必需角色齐全且跨模型家族后才能冻结</small></div><button class="secondary" type="button" :disabled="busy || !selectedBatch" @click="refreshBatch">刷新批次</button></header>
      <label>批次<select v-model="selectedBatchId" :disabled="busy"><option value="">尚无批次</option><option v-for="batch in batches" :key="batch.id" :value="batch.id">{{ batch.state }} · {{ batch.purpose }} · {{ batch.id }}</option></select></label>
      <template v-if="selectedBatch">
        <div class="batch-state"><strong :data-state="selectedBatch.state">{{ selectedBatch.state }}</strong><span>revision {{ selectedBatch.revision }}</span><code>policy {{ shortHash(selectedBatch.policy_sha256) }}</code></div>
        <div class="role-matrix" aria-label="教师角色矩阵">
          <div v-for="role in requiredRoles" :key="role.value" :data-ready="selectedBatch.role_bindings.some((item) => item.role === role.value && Boolean(item.required))">
            <strong>{{ role.label }}</strong><span>{{ selectedBatch.role_bindings.some((item) => item.role === role.value && Boolean(item.required)) ? '已绑定' : '缺失' }}</span>
          </div>
        </div>
        <p v-if="!hasDistinctReviewerFamily" class="family-gate">
          至少一个复核/裁决角色必须使用不同模型家族，避免同一模型家族形成伪共识。
        </p>
        <div v-if="selectedBatch.state === 'draft'" class="role-form" @input="roleDirty = true" @change="roleDirty = true">
          <label>Teacher<select v-model="roleForm.teacher_profile_id" :disabled="busy"><option value="">请选择</option><option v-for="teacher in teachers" :key="teacher.id" :value="teacher.id">{{ teacherLabel(teacher.id) }}</option></select></label>
          <label>角色<select v-model="roleForm.role" :disabled="busy"><option v-for="role in roles" :key="role.value" :value="role.value">{{ role.label }}</option></select></label>
          <label>序号<input v-model.number="roleForm.ordinal" type="number" min="1" :disabled="busy" /></label>
          <button class="secondary add-role" type="button" :disabled="busy || !roleForm.teacher_profile_id" @click="submitRole">添加必需绑定</button>
        </div>
        <div class="transition-actions">
          <button v-if="selectedBatch.state === 'draft'" type="button" :disabled="busy || !canFreeze" @click="transition('freeze')">冻结批次</button>
          <button v-if="selectedBatch.state === 'frozen'" type="button" :disabled="busy" @click="transition('start')">开始</button>
          <button v-if="selectedBatch.state === 'running'" type="button" :disabled="busy" @click="transition('pause')">暂停</button>
          <button v-if="selectedBatch.state === 'paused'" type="button" :disabled="busy" @click="transition('resume')">继续</button>
          <button v-if="['draft', 'frozen', 'running', 'paused'].includes(selectedBatch.state)" class="danger" type="button" :disabled="busy" @click="transition('cancel')">取消</button>
        </div>
        <div class="budget-grid" aria-label="批次预算状态">
          <div><span>Calls</span><strong>{{ selectedBatch.budget.calls }} / {{ selectedBatch.max_calls }}</strong></div>
          <div><span>Input</span><strong>{{ selectedBatch.budget.input_tokens }} / {{ selectedBatch.max_input_tokens }}</strong></div>
          <div><span>Output</span><strong>{{ selectedBatch.budget.output_tokens }} / {{ selectedBatch.max_output_tokens }}</strong></div>
          <div><span>Cost</span><strong>{{ selectedBatch.budget.cost_micros }} / {{ selectedBatch.max_cost_micros }} {{ selectedBatch.budget_currency }}</strong></div>
        </div>
        <p v-if="terminalExplanation" class="terminal-explanation" :data-state="selectedBatch.state">
          {{ terminalExplanation }}
        </p>

        <div v-if="selectedBatch.state === 'running'" class="generate-form" @input="generateDirty = true" @change="generateDirty = true">
          <label>冻结工作项<select v-model="generateForm.chunk_id" class="worklist-chunk" :disabled="busy || !generateForm.role_binding_id"><option value="">请选择</option><option v-for="item in generatorWorkItems" :key="`${item.generator_role_binding_id}:${item.chunk_id}`" :value="item.chunk_id">#{{ item.ordinal }} · {{ item.chunk_id }}</option></select></label>
          <label>生成教师<select v-model="generateForm.role_binding_id" class="generator-binding" :disabled="busy"><option value="">请选择</option><option v-for="binding in generatorBindings" :key="binding.id" :value="binding.id">{{ generatorBindingLabel(binding) }}</option></select></label>
          <button class="primary generate" type="button" :disabled="busy || !generateForm.chunk_id.trim() || !generateForm.role_binding_id" @click="generateChunk">生成该 chunk</button>
        </div>

        <div class="attempts" aria-label="教师 attempts 与收据">
          <article v-for="attempt in selectedBatch.attempts" :key="attempt.id" :data-state="attempt.state">
            <header><strong>{{ attempt.state }}</strong><span>#{{ attempt.attempt_no }} · {{ attempt.resolved_model }}</span><small>{{ attempt.latency_ms ?? '—' }} ms</small></header>
            <p v-if="attempt.error_code" class="attempt-error">{{ attempt.failure_stage || 'unknown' }} · {{ attempt.error_code }}</p>
            <div class="hashes"><code>request {{ shortHash(attempt.request_sha256) }}</code><code>raw {{ shortHash(attempt.raw_sha256) }}</code><code>parsed {{ shortHash(attempt.parsed_sha256) }}</code><code>filtered {{ shortHash(attempt.filtered_sha256) }}</code></div>
            <footer><span>{{ attempt.input_tokens ?? 0 }} in / {{ attempt.output_tokens ?? 0 }} out · {{ attempt.cost_micros ?? 0 }} {{ attempt.cost_currency ?? selectedBatch.budget_currency }}</span><code v-if="attempt.atom_attempt_id">atom {{ attempt.atom_attempt_id }}</code><button v-if="attempt.atom_attempt_id" type="button" class="open-candidate" :disabled="busy" @click="openAttemptCandidate(attempt.atom_attempt_id)">打开候选</button><button v-if="attempt.state === 'outcome_unknown'" type="button" class="secondary confirm-attempt-failed" :disabled="busy || resolvingAttemptId === attempt.id" @click="confirmAttemptFailed(attempt)">确认失败（允许重试）</button></footer>
          </article>
          <p v-if="!selectedBatch.attempts.length" class="empty">尚无教师 attempt。失败重试会创建新 attempt，不覆盖旧收据。</p>
        </div>

        <section class="review-queue" aria-label="交叉复核风险队列">
          <header>
            <div><strong>交叉复核风险队列</strong><small>确定性 validator → 逐字复核 → 分类复核 → 按风险触发 Judge-C</small></div>
            <div class="queue-actions">
              <button class="secondary" type="button" :disabled="busy" @click="refreshReviewQueue">刷新队列</button>
              <button class="secondary reconcile-batch" type="button" :disabled="busy" @click="reconcileBatch">对账结果未知</button>
            </div>
          </header>
          <p class="truth-note">队列完成只表示机器复核结束；任何教师共识、风险等级或批次终态都不代表人工批准。</p>
          <div class="queue-summary" aria-label="风险队列汇总">
            <span>全部 <strong>{{ reviewQueue.summary.total }}</strong></span>
            <span data-risk="high">高 <strong>{{ reviewQueue.summary.high }}</strong></span>
            <span data-risk="medium">中 <strong>{{ reviewQueue.summary.medium }}</strong></span>
            <span data-risk="low">低 <strong>{{ reviewQueue.summary.low }}</strong></span>
            <span>待人工 <strong>{{ reviewQueue.summary.ready_for_human }}</strong></span>
            <span>失败 <strong>{{ reviewQueue.summary.failed }}</strong></span>
            <span>处理中 <strong>{{ reviewQueue.summary.pending }}</strong></span>
          </div>
          <div class="queue-filters">
            <label>风险
              <select v-model="reviewFilters.risk" class="risk-filter" :disabled="busy">
                <option value="">全部</option><option value="high">高</option><option value="medium">中</option><option value="low">低</option>
              </select>
            </label>
            <label>状态
              <select v-model="reviewFilters.state" class="review-state-filter" :disabled="busy">
                <option value="">全部</option>
                <option value="awaiting_primary">等待候选</option><option value="deterministic_checked">确定性检查完成</option>
                <option value="awaiting_quote_review">等待逐字复核</option><option value="awaiting_classification_review">等待分类复核</option>
                <option value="awaiting_judge">等待 Judge-C</option><option value="risk_scored">风险已计算</option>
                <option value="ready_for_human">等待人工</option><option value="failed">失败</option><option value="cancelled">取消</option>
              </select>
            </label>
            <label>分歧
              <select v-model="reviewFilters.disagreement" class="disagreement-filter" :disabled="busy">
                <option value="">全部</option><option value="true">仅分歧</option><option value="false">仅无分歧</option>
              </select>
            </label>
          </div>
          <div v-if="selectedBatch.state === 'running'" class="review-start-form" @input="reviewDirty = true">
            <label>候选 ID<input v-model="reviewForm.candidate_id" :disabled="busy" placeholder="对指定候选运行交叉复核" /></label>
            <button class="primary run-cross-review" type="button" :disabled="busy || !reviewForm.candidate_id.trim()" @click="startCrossReview">运行交叉复核</button>
          </div>
          <div class="review-units">
            <article v-for="unit in reviewQueue.items" :key="unit.id" :data-unit-id="unit.id" :data-risk="unit.risk || 'pending'" :data-state="unit.state">
              <header>
                <div class="candidate-title"><strong>{{ unit.candidate.title || unit.target_candidate_id }}</strong><code>{{ unit.candidate.atom_kind || 'unknown' }}</code></div>
                <div class="review-state"><span>{{ riskLabel(unit.risk) }}</span><em>{{ reviewStateLabel(unit.state) }}</em></div>
              </header>
              <div class="candidate-contract">
                <code>{{ unit.target_candidate_id }}</code>
                <span>{{ unit.candidate.binding_status || 'binding unknown' }}</span>
                <span>{{ unit.candidate.review_state || 'review unknown' }}</span>
                <span>{{ unit.candidate.is_current === false ? '历史 revision' : 'current revision' }}</span>
              </div>
              <ul v-if="unit.risk_reasons.length" class="risk-reasons"><li v-for="reason in unit.risk_reasons" :key="reason">{{ reason }}</li></ul>
              <div v-if="unit.validator_receipts.length" class="validator-receipts">
                <span v-for="receipt in unit.validator_receipts" :key="receipt.id" :data-result="receipt.result">
                  validator {{ receipt.validator }} · {{ receipt.result }} · {{ shortHash(receipt.report_sha256) }}
                </span>
              </div>
              <div class="review-receipts">
                <span v-for="receipt in unit.review_receipts" :key="receipt.id" :data-verdict="receipt.verdict">
                  {{ roleLabel(receipt.role) }} · {{ receipt.verdict }} · {{ shortHash(receipt.rationale_sha256) }}
                </span>
                <span class="judge-state" :data-triggered="hasJudgeReceipt(unit)">
                  {{ hasJudgeReceipt(unit) ? 'Judge-C 已触发' : unit.state === 'awaiting_judge' ? 'Judge-C 等待触发' : 'Judge-C 未触发（无需）' }}
                </span>
              </div>
              <div v-if="unit.reviewer_attempts.length" class="reviewer-attempts" aria-label="Reviewer attempts">
                <code v-for="attempt in unit.reviewer_attempts" :key="attempt.id" :data-state="attempt.state">
                  #{{ attempt.attempt_no }} {{ attempt.state }} · {{ attempt.id }}
                </code>
              </div>
              <p v-if="hasOutcomeUnknown(unit)" class="outcome-unknown">结果未知，必须先对账；系统不会盲目重试或重复计费。</p>
              <p v-if="unit.failure_stage" class="attempt-error">失败阶段：{{ unit.failure_stage }}</p>
              <footer>
                <span>{{ unit.reviewer_attempts.length }} 个 reviewer attempts · revision {{ unit.revision }}</span>
                <button class="secondary open-review-candidate" type="button" :disabled="busy" @click="emit('open-candidate', unit.target_candidate_id)">打开该候选</button>
                <button v-if="selectedBatch.state === 'running' && unit.state === 'failed' && !hasOutcomeUnknown(unit)" class="secondary retry-review" type="button" :disabled="busy || actingReviewUnitId === unit.id" @click="retryReview(unit)">新 attempt 重试</button>
              </footer>
            </article>
            <p v-if="!reviewQueue.items.length" class="empty">当前筛选下没有交叉复核单元。先生成候选，再按候选 ID 运行交叉复核。</p>
          </div>
        </section>
      </template>
    </article>
  </section>
</template>

<style scoped>
.mf3-workbench { display: grid; gap: 16px; margin-top: 24px; padding: 18px; border: 1px solid #cfe1dc; border-radius: 10px; background: #fff; color: #253639; }.workbench-heading,.panel>header,.attempts article>header,.attempts article>footer { display: flex; align-items: center; justify-content: space-between; gap: 12px; }.workbench-heading span,.panel>header>span { color: #0f766e; font-size: 11px; font-weight: 800; letter-spacing: .08em; }.workbench-heading h2 { margin: 3px 0 0; font-size: 21px; }.workbench-heading strong { color: #617074; font-size: 12px; }.workbench-heading strong[data-busy=true] { color: #a16207; }.truth-note { margin: -8px 0 0; color: #617074; font-size: 13px; }.error-banner,.notice-banner,.project-required { margin: 0; border-radius: 7px; padding: 9px 11px; font-size: 13px; }.error-banner { border: 1px solid #fecaca; background: #fef2f2; color: #991b1b; }.notice-banner { border: 1px solid #bfe5d8; background: #f0fdf8; color: #166534; }.project-required { border: 1px dashed #d4b66c; background: #fffbeb; color: #854d0e; }.config-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }.panel { display: grid; gap: 12px; min-width: 0; border: 1px solid #dce7e5; border-radius: 9px; padding: 14px; background: #fbfdfc; }.panel.disabled { opacity: .62; }.panel>header>div { display: grid; flex: 1; gap: 2px; }.panel>header small { color: #697a7d; }.form-grid,.batch-form,.role-form,.generate-form { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); gap: 10px; }.batch-form { grid-template-columns: repeat(3,minmax(0,1fr)); }.role-form,.generate-form { grid-template-columns: 2fr 1.5fr .6fr auto; align-items: end; }.generate-form { grid-template-columns: 2fr 2fr auto; }.wide { grid-column: 1/-1; }label { display: grid; gap: 4px; color: #526367; font-size: 12px; }input,select,button { min-height: 34px; border: 1px solid #bdcfcb; border-radius: 6px; padding: 6px 8px; background: #fff; color: inherit; }button { cursor: pointer; font-weight: 700; }button:disabled { cursor: not-allowed; opacity: .5; }.primary { border-color: #0f766e; background: #0f766e; color: #fff; }.secondary { background: #edf8f5; color: #0f5f59; }.danger { border-color: #fecaca; color: #b42318; }.receipt { overflow-wrap: anywhere; color: #516568; font-size: 11px; }.teacher-list { display: grid; gap: 5px; margin: 0; padding: 0; list-style: none; }.teacher-list li { display: grid; grid-template-columns: 1.4fr 1fr 1fr; gap: 8px; border-top: 1px solid #e1ebe8; padding-top: 6px; font-size: 11px; }.batch-state,.transition-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 9px; }.batch-state>strong { border-radius: 999px; padding: 4px 9px; background: #e0f2fe; color: #075985; }.role-matrix,.budget-grid { display: grid; grid-template-columns: repeat(4,1fr); gap: 8px; }.role-matrix>div,.budget-grid>div { display: grid; gap: 3px; border: 1px solid #e1ebe8; border-radius: 7px; padding: 8px; background: #fff; font-size: 12px; }.role-matrix>div[data-ready=true] { border-color: #86d3b9; background: #ecfdf5; }.role-matrix>div[data-ready=false] span { color: #b42318; }.budget-grid span { color: #68787b; }.attempts { display: grid; gap: 8px; }.attempts article { display: grid; gap: 7px; border-left: 4px solid #9fb7b1; border-radius: 6px; padding: 9px; background: #fff; }.attempts article[data-state=succeeded] { border-left-color: #16a34a; }.attempts article[data-state=failed],.attempts article[data-state=outcome_unknown] { border-left-color: #dc2626; }.attempts header span,.attempts header small,.attempts footer { color: #617074; font-size: 11px; }.hashes { display: grid; grid-template-columns: repeat(4,1fr); gap: 5px; }.hashes code { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }.attempt-error { margin: 0; color: #b42318; }.empty { margin: 0; color: #697a7d; font-size: 12px; }
.family-gate,.terminal-explanation,.outcome-unknown { margin: 0; border-radius: 6px; padding: 8px 10px; font-size: 12px; }.family-gate { border: 1px solid #fed7aa; background: #fff7ed; color: #9a3412; }.terminal-explanation { border: 1px solid #cbd5e1; background: #f8fafc; color: #334155; }.terminal-explanation[data-state='completed_with_errors'],.terminal-explanation[data-state='budget_exhausted'],.terminal-explanation[data-state='failed'] { border-color: #fed7aa; background: #fff7ed; color: #9a3412; }.review-queue { display: grid; gap: 11px; border-top: 1px solid #dce7e5; padding-top: 14px; }.review-queue>header,.review-units article>header,.review-units article>footer { display: flex; align-items: center; justify-content: space-between; gap: 10px; }.review-queue>header>div:first-child { display: grid; gap: 2px; }.queue-actions { display: flex; gap: 7px; }.queue-summary { display: grid; grid-template-columns: repeat(7,minmax(0,1fr)); gap: 6px; }.queue-summary span { display: grid; gap: 3px; border: 1px solid #dce7e5; border-radius: 6px; padding: 7px; background: #fff; color: #617074; font-size: 11px; }.queue-summary span[data-risk='high'] { border-color: #fca5a5; }.queue-summary span[data-risk='medium'] { border-color: #fdba74; }.queue-summary span[data-risk='low'] { border-color: #86efac; }.queue-filters { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 8px; }.review-start-form { display: grid; grid-template-columns: 1fr auto; align-items: end; gap: 8px; }.review-units { display: grid; gap: 8px; }.review-units article { display: grid; gap: 8px; border-left: 5px solid #94a3b8; border-radius: 7px; padding: 10px; background: #fff; }.review-units article[data-risk='high'] { border-left-color: #dc2626; }.review-units article[data-risk='medium'] { border-left-color: #ea580c; }.review-units article[data-risk='low'] { border-left-color: #16a34a; }.candidate-title,.review-state { display: flex; align-items: center; gap: 7px; }.review-state span { border-radius: 999px; padding: 3px 7px; background: #eef2ff; font-size: 11px; }.review-state em { color: #617074; font-size: 11px; font-style: normal; }.candidate-contract,.validator-receipts,.review-receipts,.reviewer-attempts { display: flex; flex-wrap: wrap; gap: 6px; }.candidate-contract span,.validator-receipts span,.review-receipts span,.reviewer-attempts code { border-radius: 4px; padding: 3px 6px; background: #f1f5f4; color: #4b5e61; font-size: 11px; }.validator-receipts span[data-result='failed'],.review-receipts span[data-verdict='disagree'],.review-receipts span[data-verdict='uncertain'],.review-receipts span[data-verdict='needs_human'],.reviewer-attempts code[data-state='failed'],.reviewer-attempts code[data-state='outcome_unknown'] { background: #fef2f2; color: #b42318; }.risk-reasons { display: flex; flex-wrap: wrap; gap: 5px; margin: 0; padding: 0; list-style: none; }.risk-reasons li { border-radius: 999px; padding: 3px 7px; background: #fff7ed; color: #9a3412; font-size: 11px; }.outcome-unknown { border: 1px solid #fecaca; background: #fef2f2; color: #991b1b; }
@media (max-width: 900px) { .config-grid { grid-template-columns: 1fr; }.batch-form,.role-matrix,.budget-grid,.hashes,.queue-summary { grid-template-columns: repeat(2,1fr); }.role-form,.generate-form { grid-template-columns: 1fr; } }@media (max-width: 560px) { .form-grid,.batch-form,.role-matrix,.budget-grid,.hashes,.queue-summary,.queue-filters,.review-start-form { grid-template-columns: 1fr; }.workbench-heading,.panel>header,.review-queue>header,.review-units article>header,.review-units article>footer { align-items: stretch; flex-direction: column; } }
</style>
