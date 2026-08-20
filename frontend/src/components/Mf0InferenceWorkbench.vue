<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import type { AutoDLProfile } from '@/api/autodl'
import {
  Mf0InferenceApiError,
  createInferencePair,
  fetchInferencePair,
  fetchInferencePairs,
  fetchInferenceReadiness,
  submitInferenceCandidate,
  type Mf0InferencePair,
  type Mf0InferenceRun,
} from '@/api/inference'

const props = defineProps<{ profiles: AutoDLProfile[] }>()
const emit = defineEmits<{ pairsChanged: [pairs: Mf0InferencePair[]] }>()

const gateLabels: Record<string, string> = {
  selection_current: '选型 generation 为 current',
  selection_exact_200: '选型集精确包含 200 个 chunk',
  gold_frozen: 'Gold 已冻结且有效',
  profile_enabled: 'AutoDL Profile 已启用',
  host_key_confirmed: 'AutoDL 主机指纹已确认',
  instance_bound: '远端实例 marker 已绑定',
  toolchain_bootstrap_succeeded: '固定工具链 bootstrap 已成功',
  training_preflight_succeeded: '真实 training preflight 已成功',
}

const selectedProfileId = ref('')
const readiness = ref<Awaited<ReturnType<typeof fetchInferenceReadiness>> | null>(null)
const pairs = ref<Mf0InferencePair[]>([])
const selectedPairId = ref('')
const confirmed = ref(false)
const busy = ref(false)
const error = ref('')
const notice = ref('')
let loadVersion = 0

const selectedProfile = computed(
  () => props.profiles.find((profile) => profile.id === selectedProfileId.value) ?? null,
)
const profilePairs = computed(() =>
  pairs.value.filter((pair) => pair.profile_id === selectedProfileId.value),
)
const currentPair = computed(
  () => profilePairs.value.find((pair) => pair.id === selectedPairId.value) ?? null,
)
const gateRows = computed(() =>
  readiness.value
    ? Object.entries(readiness.value.gates).map(([id, passed]) => ({
        id,
        label: gateLabels[id] ?? id,
        passed,
      }))
    : [],
)
const hasPairForCurrentInputs = computed(() =>
  profilePairs.value.some(
    (pair) =>
      pair.selection_generation_id === readiness.value?.selection?.generation_id &&
      pair.gold_generation_id === readiness.value?.gold?.gold_generation_id,
  ),
)
const canCreatePair = computed(
  () =>
    Boolean(
      selectedProfile.value &&
        readiness.value?.ready &&
        readiness.value.selection &&
        readiness.value.gold,
    ) &&
    confirmed.value &&
    !hasPairForCurrentInputs.value &&
    !busy.value,
)
const orderedRuns = computed(() => {
  const pair = currentPair.value
  if (!pair) return []
  const order = new Map(
    (readiness.value?.candidates ?? []).map((candidate, index) => [candidate.candidate_id, index]),
  )
  return [...pair.runs].sort(
    (left, right) =>
      (order.get(left.candidate_id) ?? Number.MAX_SAFE_INTEGER) -
      (order.get(right.candidate_id) ?? Number.MAX_SAFE_INTEGER),
  )
})
const nextRun = computed(() => orderedRuns.value.find((run) => run.state !== 'succeeded') ?? null)
const canSubmitNext = computed(() => {
  const run = nextRun.value
  if (!currentPair.value || !run || busy.value) return false
  if (run.state === 'planned' || run.state === 'failed') return true
  return (
    (run.state === 'submitting' || run.state === 'remote_unknown') &&
    Boolean(run.request_id)
  )
})

function describeError(reason: unknown, fallback: string): string {
  if (reason instanceof Mf0InferenceApiError) {
    const request = reason.requestId ? ` · request ${reason.requestId}` : ''
    return `${reason.message}（${reason.code}${request}）`
  }
  return reason instanceof Error ? reason.message : fallback
}

function shortHash(value: string | null | undefined): string {
  return value ? `${value.slice(0, 12)}…${value.slice(-8)}` : '等待冻结输出'
}

function progressPercent(run: Mf0InferenceRun): number {
  if (run.total_chunks <= 0) return 0
  return Math.max(0, Math.min(100, Math.round((run.completed_chunks / run.total_chunks) * 100)))
}

function upsertPair(pair: Mf0InferencePair) {
  const index = pairs.value.findIndex((item) => item.id === pair.id)
  if (index >= 0) pairs.value.splice(index, 1, pair)
  else pairs.value.unshift(pair)
  selectedPairId.value = pair.id
  emit('pairsChanged', [...pairs.value])
}

async function loadWorkspace() {
  const profileId = selectedProfileId.value
  const version = ++loadVersion
  confirmed.value = false
  notice.value = ''
  error.value = ''
  if (!profileId) {
    readiness.value = null
    pairs.value = []
    selectedPairId.value = ''
    return
  }
  busy.value = true
  try {
    const [nextReadiness, nextPairs] = await Promise.all([
      fetchInferenceReadiness(profileId),
      fetchInferencePairs(),
    ])
    if (version !== loadVersion || profileId !== selectedProfileId.value) return
    readiness.value = nextReadiness
    pairs.value = nextPairs
    emit('pairsChanged', [...pairs.value])
    const available = nextPairs.filter((pair) => pair.profile_id === profileId)
    if (!available.some((pair) => pair.id === selectedPairId.value)) {
      selectedPairId.value = available[0]?.id ?? ''
    }
  } catch (reason) {
    if (version === loadVersion) {
      readiness.value = null
      pairs.value = []
      selectedPairId.value = ''
      error.value = describeError(reason, '读取真实推理准备状态失败')
    }
  } finally {
    if (version === loadVersion) busy.value = false
  }
}

async function createPair() {
  if (!canCreatePair.value || !readiness.value?.selection || !readiness.value.gold) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const pair = await createInferencePair({
      profile_id: selectedProfileId.value,
      selection_generation_id: readiness.value.selection.generation_id,
      gold_generation_id: readiness.value.gold.gold_generation_id,
    })
    upsertPair(pair)
    confirmed.value = false
    notice.value = 'paired run 已建立；尚未产生任何模型输出。'
  } catch (reason) {
    error.value = describeError(reason, '建立真实双模型推理任务失败')
  } finally {
    busy.value = false
  }
}

async function refreshCurrentPair() {
  if (!currentPair.value || busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    upsertPair(await fetchInferencePair(currentPair.value.id))
  } catch (reason) {
    error.value = describeError(reason, '刷新真实推理进度失败')
  } finally {
    busy.value = false
  }
}

async function submitNextCandidate() {
  const pair = currentPair.value
  const run = nextRun.value
  if (!pair || !run || !canSubmitNext.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const requestId =
      run.state === 'submitting' || run.state === 'remote_unknown'
        ? (run.request_id ?? undefined)
        : undefined
    upsertPair(await submitInferenceCandidate(pair.id, run.candidate_id, requestId))
    notice.value = `${run.candidate_id} 已按固定顺序提交；请刷新查看远端进度。`
  } catch (reason) {
    error.value = describeError(reason, '提交固定候选推理失败')
  } finally {
    busy.value = false
  }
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

defineExpose({ flushBeforeClose: () => !busy.value })
</script>

<template>
  <section class="inference-section" aria-label="MF-0 真实双模型推理">
    <div class="section-heading">
      <div>
        <span class="eyebrow">REAL BASE MODEL INFERENCE</span>
        <h2>Qwen2.5 与 Qwen3 固定候选推理</h2>
      </div>
      <span class="truth-note">只生成并冻结双份输出 · 不评分 · 不盲评 · 不形成推荐</span>
    </div>

    <div class="inference-toolbar">
      <label>
        AutoDL 实例
        <select v-model="selectedProfileId" :disabled="busy || !profiles.length">
          <option v-if="!profiles.length" value="">尚无实例配置</option>
          <option v-for="profile in profiles" :key="profile.id" :value="profile.id">
            {{ profile.name }} · {{ profile.username }}@{{ profile.host }}:{{ profile.port }}
          </option>
        </select>
      </label>
      <label v-if="profilePairs.length">
        paired run
        <select v-model="selectedPairId" :disabled="busy">
          <option v-for="pair in profilePairs" :key="pair.id" :value="pair.id">
            {{ pair.id }} · {{ pair.state }}
          </option>
        </select>
      </label>
      <button type="button" class="inference-secondary" :disabled="busy || !selectedProfileId" @click="loadWorkspace">
        {{ busy ? '正在读取…' : '刷新准备状态' }}
      </button>
    </div>

    <p v-if="error" class="inference-error" role="alert">{{ error }}</p>
    <p v-if="notice" class="inference-notice" role="status">{{ notice }}</p>
    <p v-if="!profiles.length" class="inference-empty">
      请先完成 AutoDL 连接、主机指纹确认、固定工具链 bootstrap 与 training preflight。
    </p>

    <template v-if="readiness">
      <div class="readiness-grid">
        <article class="binding-card">
          <span>SELECTION INPUT</span>
          <strong>{{ readiness.selection?.generation_id ?? '未找到 current generation' }}</strong>
          <code>{{ shortHash(readiness.selection?.root_sha256) }}</code>
          <small>{{ readiness.selection?.chunk_count ?? 0 }} chunks · {{ readiness.selection?.contract_status ?? 'blocked' }}</small>
        </article>
        <article class="binding-card">
          <span>HUMAN GOLD</span>
          <strong>{{ readiness.gold?.gold_generation_id ?? '未找到 frozen Gold' }}</strong>
          <code>{{ shortHash(readiness.gold?.root_sha256) }}</code>
          <small>{{ readiness.gold?.record_count ?? 0 }} records · {{ readiness.gold?.item_count ?? 0 }} items</small>
        </article>
        <article class="binding-card binding-card--profile">
          <span>REMOTE PROFILE</span>
          <strong>{{ selectedProfile?.name ?? readiness.profile_id }}</strong>
          <code>{{ readiness.profile_id }}</code>
          <small>{{ readiness.ready ? '全部真实运行门禁已通过' : '仍有门禁未通过' }}</small>
        </article>
      </div>

      <div class="gate-strip" aria-label="真实推理门禁">
        <div v-for="gate in gateRows" :key="gate.id" :data-state="gate.passed ? 'pass' : 'blocked'">
          <span>{{ gate.passed ? 'PASS' : 'BLOCKED' }}</span>
          <strong>{{ gate.label }}</strong>
        </div>
      </div>

      <div class="candidate-strip">
        <article v-for="(candidate, index) in readiness.candidates" :key="candidate.candidate_id">
          <span>{{ String(index + 1).padStart(2, '0') }} · 固定顺序</span>
          <strong>{{ candidate.repository }}</strong>
          <code>{{ candidate.revision }}</code>
          <small>{{ candidate.candidate_id }} · thinking={{ candidate.thinking }}</small>
        </article>
      </div>

      <div class="pair-create-row">
        <label>
          <input
            v-model="confirmed"
            type="checkbox"
            :disabled="busy || !readiness.ready || hasPairForCurrentInputs"
          />
          <span>我确认运行真实基础模型推理；本操作只产生输出，不代表完成 A/B、评分或推荐。</span>
        </label>
        <div>
          <small v-if="hasPairForCurrentInputs">当前选型与 Gold 已有唯一 paired run，请继续使用该任务。</small>
          <button type="button" class="inference-primary" :disabled="!canCreatePair" @click="createPair">
            {{ busy ? '正在建立…' : '建立真实 paired run' }}
          </button>
        </div>
      </div>

      <article v-if="currentPair" class="pair-panel">
        <header>
          <div>
            <span>PAIR {{ currentPair.state }}</span>
            <strong>{{ currentPair.id }}</strong>
            <small>{{ currentPair.selection_generation_id }} · {{ currentPair.gold_generation_id }}</small>
          </div>
          <button type="button" class="inference-secondary" :disabled="busy" @click="refreshCurrentPair">
            刷新双模型进度
          </button>
        </header>

        <div class="run-grid">
          <article v-for="(run, index) in orderedRuns" :key="run.candidate_id" class="run-card" :data-state="run.state">
            <div class="run-heading">
              <span>{{ String(index + 1).padStart(2, '0') }}</span>
              <div><strong>{{ run.candidate_id }}</strong><small>{{ run.repository }}</small></div>
              <em>{{ run.state }}</em>
            </div>
            <code class="run-revision">{{ run.revision }}</code>
            <div
              class="progress-track"
              role="progressbar"
              :aria-label="`${run.candidate_id} 推理进度`"
              :aria-valuenow="run.completed_chunks"
              :aria-valuemin="0"
              :aria-valuemax="run.total_chunks"
            >
              <span :style="{ width: `${progressPercent(run)}%` }" />
            </div>
            <div class="run-meta">
              <strong>{{ run.completed_chunks }}/{{ run.total_chunks }}</strong>
              <span>{{ progressPercent(run) }}%</span>
            </div>
            <dl>
              <div><dt>remote task</dt><dd>{{ run.remote_task_id ?? '尚未提交' }}</dd></div>
              <div><dt>output manifest</dt><dd><code>{{ shortHash(run.output_manifest_sha256) }}</code></dd></div>
              <div v-if="run.error_code"><dt>error</dt><dd>{{ run.error_code }}</dd></div>
            </dl>
          </article>
        </div>

        <div class="pair-actions">
          <div>
            <strong v-if="currentPair.two_real_outputs_ready">两份真实输出已冻结</strong>
            <strong v-else>真实输出尚未齐备</strong>
            <span>输出未评分、未盲评、未形成推荐；Qwen2.5 仍是唯一默认模型。</span>
          </div>
          <button
            v-if="nextRun"
            type="button"
            class="inference-primary"
            :disabled="!canSubmitNext"
            @click="submitNextCandidate"
          >
            {{ nextRun.state === 'planned' ? `提交 ${nextRun.candidate_id}` : `恢复提交 ${nextRun.candidate_id}` }}
          </button>
        </div>
      </article>

      <p class="inference-caveat">{{ readiness.caveat }}</p>
    </template>
  </section>
</template>

<style scoped>
.inference-section { margin-top: 2.5rem; }
.inference-toolbar { padding: 1rem; border: 1px solid #c8cec8; background: #f7f6f1; display: grid; grid-template-columns: minmax(18rem, 1fr) minmax(18rem, 1fr) auto; gap: .8rem; align-items: end; }
.inference-toolbar label { display: grid; gap: .35rem; color: #65736e; font-size: .75rem; }
.inference-toolbar select { width: 100%; min-height: 2.65rem; padding: .55rem .65rem; border: 1px solid #adb8b2; color: #203a33; background: #fff; font: inherit; }
.inference-primary, .inference-secondary { min-height: 2.65rem; padding: 0 1rem; border: 1px solid #0f766e; font: inherit; cursor: pointer; }
.inference-primary { color: #fff; background: #0f766e; }
.inference-secondary { color: #27443c; background: transparent; }
.inference-primary:disabled, .inference-secondary:disabled { opacity: .48; cursor: not-allowed; }
.inference-error, .inference-notice, .inference-empty, .inference-caveat { margin: 1rem 0 0; padding: .85rem 1rem; overflow-wrap: anywhere; }
.inference-error { border-left: .25rem solid #b45b4c; color: #713f36; background: #f5e6e1; }
.inference-notice { border-left: .25rem solid #3f9d83; color: #285f51; background: #e4f1ec; }
.inference-empty, .inference-caveat { border-left: .25rem solid #d59b55; color: #6c5234; background: #f4eadb; }
.readiness-grid { margin-top: 1rem; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); border: 1px solid #c8cec8; background: #f7f6f1; }
.binding-card { min-width: 0; padding: 1rem; border-right: 1px solid #cfd5d0; display: grid; gap: .45rem; }
.binding-card:last-child { border-right: 0; }
.binding-card > span, .candidate-strip span, .pair-panel header span { color: #0f766e; font: 700 .66rem Consolas, monospace; letter-spacing: .08em; }
.binding-card strong, .binding-card code, .candidate-strip strong, .candidate-strip code { overflow-wrap: anywhere; }
.binding-card code, .candidate-strip code, .run-revision { color: #52645e; font-size: .68rem; }
.binding-card small, .candidate-strip small { color: #73807b; }
.gate-strip { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); border: 1px solid #c8cec8; border-top: 0; }
.gate-strip > div { min-height: 4.2rem; padding: .75rem 1rem; border-right: 1px solid #d6dbd7; border-bottom: 1px solid #d6dbd7; display: grid; gap: .25rem; align-content: center; }
.gate-strip span { width: max-content; color: #7e5638; font: 700 .62rem Consolas, monospace; }
.gate-strip [data-state='pass'] span { color: #0f766e; }
.gate-strip strong { color: #42514c; font-size: .78rem; }
.candidate-strip { margin-top: 1rem; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1px; border: 1px solid #c8cec8; background: #c8cec8; }
.candidate-strip article { min-width: 0; padding: 1rem; background: #f7f6f1; display: grid; gap: .4rem; }
.pair-create-row { margin-top: 1rem; padding: 1rem; border: 1px solid #c8cec8; background: #eef0eb; display: flex; justify-content: space-between; gap: 1rem; align-items: center; }
.pair-create-row > label { max-width: 48rem; color: #344a44; display: flex; gap: .65rem; align-items: flex-start; line-height: 1.55; }
.pair-create-row > div { display: grid; gap: .4rem; justify-items: end; }
.pair-create-row small { max-width: 28rem; color: #7a664d; text-align: right; }
.pair-panel { margin-top: 1rem; border: 1px solid #bec6c0; background: #f7f6f1; }
.pair-panel > header { padding: 1rem; border-bottom: 1px solid #cbd1cc; background: #e9ece7; display: flex; justify-content: space-between; gap: 1rem; align-items: center; }
.pair-panel header > div { min-width: 0; display: grid; gap: .3rem; }
.pair-panel header strong, .pair-panel header small { overflow-wrap: anywhere; }
.pair-panel header small { color: #74807c; }
.run-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
.run-card { min-width: 0; padding: 1rem; border-right: 1px solid #cbd1cc; }
.run-card:last-child { border-right: 0; }
.run-heading { display: grid; grid-template-columns: 2.2rem minmax(0, 1fr) auto; gap: .65rem; align-items: center; }
.run-heading > span { color: #0f766e; font: 700 .72rem Consolas, monospace; }
.run-heading div { min-width: 0; display: grid; gap: .18rem; }
.run-heading small { color: #74807c; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.run-heading em { padding: .25rem .45rem; color: #6e5a3e; background: #f4eadb; font: normal .64rem Consolas, monospace; }
.run-card[data-state='succeeded'] .run-heading em { color: #1f604f; background: #e4f1ec; }
.run-card[data-state='failed'] .run-heading em { color: #7b3f35; background: #f5e6e1; }
.run-revision { margin-top: .8rem; display: block; overflow-wrap: anywhere; }
.progress-track { height: .5rem; margin-top: 1rem; background: #d9dfdb; overflow: hidden; }
.progress-track span { height: 100%; background: #0f766e; display: block; transition: width .2s ease-out; }
.run-meta { margin-top: .4rem; display: flex; justify-content: space-between; color: #53655f; font-size: .75rem; }
.run-card dl { margin: 1rem 0 0; display: grid; gap: .45rem; }
.run-card dl div { display: grid; grid-template-columns: 7rem minmax(0, 1fr); gap: .5rem; }
.run-card dt { color: #7b8581; font-size: .68rem; }
.run-card dd { margin: 0; color: #394d47; font-size: .72rem; overflow-wrap: anywhere; }
.pair-actions { padding: 1rem; border-top: 1px solid #cbd1cc; background: #eef0eb; display: flex; justify-content: space-between; gap: 1rem; align-items: center; }
.pair-actions > div { display: grid; gap: .3rem; }
.pair-actions span { color: #6d7974; font-size: .76rem; }
@media (max-width: 980px) {
  .inference-toolbar, .readiness-grid, .gate-strip, .candidate-strip, .run-grid { grid-template-columns: 1fr; }
  .binding-card, .run-card { border-right: 0; border-bottom: 1px solid #cfd5d0; }
  .pair-create-row, .pair-panel > header, .pair-actions { align-items: stretch; flex-direction: column; }
  .pair-create-row > div { justify-items: stretch; }
  .pair-create-row small { text-align: left; }
}
</style>
