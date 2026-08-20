<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  createSelectionStudy,
  fetchBlindItem,
  fetchSelectionStudies,
  finalizeSelectionStudy,
  saveBlindDecision,
  type BlindChoice,
  type BlindChoices,
  type BlindItem,
  type SelectionStudy,
} from '@/api/evaluation'

interface EvaluationPair {
  id: string
  two_real_outputs_ready: boolean
}

const props = defineProps<{ pairs: EvaluationPair[] }>()

const studies = ref<SelectionStudy[]>([])
const selectedPairId = ref('')
const selectedStudyId = ref('')
const currentItem = ref<BlindItem | null>(null)
const reviewerRef = ref(localStorage.getItem('mf0-selection-reviewer') ?? '')
const busy = ref(false)
const error = ref('')
const notice = ref('')

const defaultChoices = (): BlindChoices => ({
  evidence: 'tie',
  subject: 'tie',
  over_inference: 'tie',
  classification: 'tie',
  granularity: 'tie',
  omission: 'tie',
  overall: 'tie',
})
const choices = ref<BlindChoices>(defaultChoices())

const readyPairs = computed(() => props.pairs.filter((pair) => pair.two_real_outputs_ready))
const currentStudy = computed(
  () => studies.value.find((study) => study.id === selectedStudyId.value) ?? studies.value[0] ?? null,
)
const canCreate = computed(
  () => Boolean(selectedPairId.value) && !studies.value.length && !busy.value,
)
const canSubmit = computed(
  () =>
    Boolean(currentStudy.value && currentItem.value && reviewerRef.value.trim()) &&
    currentStudy.value?.state === 'reviewing' &&
    !busy.value,
)

function describeError(reason: unknown, fallback: string) {
  return blindText(reason instanceof Error ? reason.message : fallback)
}

function shortHash(value?: string | null) {
  return value ? `${value.slice(0, 12)}…` : '—'
}

function blindText(value: string): string {
  return value.replace(
    /\b(?:qwen(?:2(?:\.5|5)?|3)(?:[._-][\w.-]+)?|candidate(?:[_\s-]*id)?|repository|revision)\b/gi,
    '[已隐藏]',
  )
}

function upsertStudy(study: SelectionStudy) {
  const index = studies.value.findIndex((item) => item.id === study.id)
  if (index >= 0) studies.value[index] = study
  else studies.value.unshift(study)
  selectedStudyId.value = study.id
}

async function loadStudies() {
  busy.value = true
  error.value = ''
  try {
    studies.value = await fetchSelectionStudies()
    selectedStudyId.value = studies.value[0]?.id ?? ''
    if (!selectedPairId.value) selectedPairId.value = readyPairs.value[0]?.id ?? ''
    await loadNextPending()
  } catch (reason) {
    error.value = describeError(reason, '读取基础模型评测失败')
  } finally {
    busy.value = false
  }
}

async function createStudy() {
  const pair = readyPairs.value.find((item) => item.id === selectedPairId.value)
  if (!pair || !canCreate.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    upsertStudy(await createSelectionStudy(pair.id))
    notice.value = '确定性评分已冻结，匿名 A/B 队列已经建立。'
    await loadNextPending()
  } catch (reason) {
    error.value = describeError(reason, '创建基础模型匿名评测失败')
  } finally {
    busy.value = false
  }
}

async function loadOrdinal(ordinal: number) {
  const study = currentStudy.value
  if (!study) return
  currentItem.value = await fetchBlindItem(study.id, ordinal)
  choices.value = currentItem.value.decision?.choices ?? defaultChoices()
}

async function loadNextPending() {
  const study = currentStudy.value
  if (!study || study.state === 'finalized') {
    currentItem.value = null
    return
  }
  await loadOrdinal(study.next_pending_ordinal ?? 0)
}

async function submitDecision() {
  const study = currentStudy.value
  const item = currentItem.value
  if (!study || !item || !canSubmit.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    localStorage.setItem('mf0-selection-reviewer', reviewerRef.value.trim())
    upsertStudy(
      await saveBlindDecision(study.id, item.id, choices.value, reviewerRef.value.trim()),
    )
    notice.value = `已保存匿名判断 ${item.ordinal + 1}/${item.total_items}`
    await loadNextPending()
  } catch (reason) {
    error.value = describeError(reason, '保存匿名判断失败')
  } finally {
    busy.value = false
  }
}

async function finalizeStudy() {
  const study = currentStudy.value
  if (!study?.can_finalize || !reviewerRef.value.trim()) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    upsertStudy(await finalizeSelectionStudy(study.id, reviewerRef.value.trim()))
    currentItem.value = null
    notice.value = '匿名判断已冻结并揭盲；唯一基础模型选择已经写入不可变报告。'
  } catch (reason) {
    error.value = describeError(reason, '冻结并生成唯一基础模型选择失败')
  } finally {
    busy.value = false
  }
}

const dimensions: Array<{ id: keyof BlindChoices; label: string }> = [
  { id: 'evidence', label: '证据充分' },
  { id: 'subject', label: '主体正确' },
  { id: 'over_inference', label: '不过度推断' },
  { id: 'classification', label: '分类准确' },
  { id: 'granularity', label: '粒度合适' },
  { id: 'omission', label: '遗漏更少' },
  { id: 'overall', label: '总体判断' },
]

function setChoice(dimension: keyof BlindChoices, value: BlindChoice) {
  choices.value = { ...choices.value, [dimension]: value }
}

onMounted(() => void loadStudies())
defineExpose({ flushBeforeClose: () => !busy.value })
</script>

<template>
  <section class="evaluation-section" aria-label="MF-0 基础模型匿名评测">
    <div class="section-heading">
      <div><span class="eyebrow">BLIND MODEL SELECTION</span><h2>确定性评分与匿名 A/B</h2></div>
      <span class="truth-note">100 个主判断 + 10 个重复控制 · 全部完成后揭盲</span>
    </div>

    <div class="evaluation-toolbar">
      <label>已冻结双输出
        <select v-model="selectedPairId" :disabled="busy || Boolean(studies.length)">
          <option v-if="!readyPairs.length" value="">尚无可评分 paired run</option>
          <option v-for="pair in readyPairs" :key="pair.id" :value="pair.id">{{ blindText(pair.id) }}</option>
        </select>
      </label>
      <button type="button" :disabled="!canCreate" @click="createStudy">计算评分并建立匿名队列</button>
      <button type="button" class="secondary" :disabled="busy" @click="loadStudies">刷新</button>
    </div>
    <p v-if="error" class="message error" role="alert">{{ error }}</p>
    <p v-if="notice" class="message notice" role="status">{{ notice }}</p>
    <p v-if="!readyPairs.length && !studies.length" class="message caveat">
      必须先冻结两套候选模型各 200 个真实 chunk 输出。当前不会用 mock 结果创建评测。
    </p>

    <article v-if="currentStudy" class="study-card">
      <header>
        <div><span>{{ currentStudy.state }}</span><strong>{{ currentStudy.id }}</strong></div>
        <code>score {{ shortHash(currentStudy.score_receipt_sha256) }}</code>
      </header>
      <div class="progress-summary">
        <strong>{{ currentStudy.total_decided }}/{{ currentStudy.total_items }}</strong>
        <span>主判断 {{ currentStudy.primary_decided }}/{{ currentStudy.primary_required }}</span>
        <span>重复控制 {{ currentStudy.control_decided }}/{{ currentStudy.control_required }}</span>
      </div>

      <template v-if="currentStudy.state !== 'finalized' && currentItem">
        <label class="reviewer">本地审核者标识
          <input v-model="reviewerRef" maxlength="128" placeholder="例如：本人-第一轮" />
        </label>
        <div class="blind-meta">
          <strong>匿名条目 {{ currentItem.ordinal + 1 }}/{{ currentItem.total_items }}</strong>
          <span>{{ blindText(currentItem.source.work_id) }} · {{ blindText(currentItem.source.chunk_id) }}</span>
        </div>
        <div class="source-box">
          <p v-for="paragraph in currentItem.source.paragraphs" :key="paragraph.paragraph_id">{{ blindText(paragraph.text) }}</p>
        </div>
        <div class="blind-columns">
          <article v-for="side in (['a', 'b'] as const)" :key="side">
            <h3>输出 {{ side.toUpperCase() }}</h3>
            <span v-if="currentItem[side].error_code" data-state="fail">候选不可用 · {{ blindText(currentItem[side].error_code) }}</span>
            <div v-if="currentItem[side].items.length" class="atom-list">
              <section v-for="atom in currentItem[side].items" :key="atom.ordinal">
                <strong>{{ blindText(atom.atom_kind) }} · {{ blindText(atom.title) }}</strong>
                <blockquote>{{ blindText(atom.model_quote) }}</blockquote>
                <p>{{ blindText(atom.observation) }}</p>
              </section>
            </div>
            <p v-else class="blind-empty">没有可解析的候选原子</p>
          </article>
        </div>
        <div class="dimension-grid">
          <div v-for="dimension in dimensions" :key="dimension.id">
            <strong>{{ dimension.label }}</strong>
            <button
              v-for="choice in (['a', 'b', 'tie'] as const)"
              :key="choice"
              type="button"
              :data-active="choices[dimension.id] === choice"
              @click="setChoice(dimension.id, choice)"
            >{{ choice === 'tie' ? '平局' : `${choice.toUpperCase()} 胜` }}</button>
          </div>
        </div>
        <div class="study-actions">
          <button type="button" :disabled="!canSubmit" @click="submitDecision">保存并进入下一条</button>
          <button type="button" class="finalize" :disabled="!currentStudy.can_finalize || !reviewerRef.trim() || busy" @click="finalizeStudy">
            冻结全部判断、揭盲并选择唯一模型
          </button>
        </div>
      </template>

      <div v-if="currentStudy.report" class="final-report">
        <span>{{ currentStudy.report.qwen3_replaces_baseline ? 'CHALLENGER SELECTED' : 'BASELINE RETAINED' }}</span>
        <h3>{{ currentStudy.report.selected_candidate_id }}</h3>
        <p>{{ currentStudy.report.decision_reason }}</p>
        <div class="gate-results">
          <div v-for="gate in currentStudy.report.gate_results" :key="gate.ordinal" :data-state="gate.passed ? 'pass' : 'fail'">
            <strong>{{ gate.passed ? 'PASS' : 'FAIL' }} · {{ gate.metric }}</strong>
            <span>{{ gate.bound }} {{ gate.operator }} {{ gate.threshold }} · actual {{ gate.value ?? 'N/A' }}</span>
          </div>
        </div>
        <code>report {{ currentStudy.report.root_sha256 }}</code>
        <p class="message caveat">{{ currentStudy.report.caveat }}</p>
      </div>
    </article>
  </section>
</template>

<style scoped>
.evaluation-section { margin-top: 2.5rem; }
.evaluation-toolbar { display: grid; grid-template-columns: minmax(22rem, 1fr) auto auto; gap: .75rem; padding: 1rem; border: 1px solid #c8cec8; background: #f7f6f1; align-items: end; }
.evaluation-toolbar label, .reviewer { display: grid; gap: .35rem; color: #65736e; font-size: .75rem; }
select, input { min-height: 2.65rem; padding: .55rem .65rem; border: 1px solid #adb8b2; background: #fff; font: inherit; }
button { min-height: 2.65rem; padding: 0 1rem; border: 1px solid #0f766e; color: #fff; background: #0f766e; cursor: pointer; }
button.secondary { color: #27443c; background: transparent; }
button:disabled { opacity: .45; cursor: not-allowed; }
.message { margin: 1rem 0 0; padding: .85rem 1rem; }
.error { color: #713f36; border-left: .25rem solid #b45b4c; background: #f5e6e1; }
.notice { color: #285f51; border-left: .25rem solid #3f9d83; background: #e4f1ec; }
.caveat { color: #6c5234; border-left: .25rem solid #d59b55; background: #f4eadb; }
.study-card { margin-top: 1rem; border: 1px solid #bec6c0; background: #f7f6f1; }
.study-card > header { padding: 1rem; border-bottom: 1px solid #cbd1cc; display: flex; justify-content: space-between; gap: 1rem; background: #e9ece7; }
.study-card > header div { display: grid; gap: .25rem; }
.study-card > header span, .final-report > span { color: #0f766e; font: 700 .66rem Consolas, monospace; letter-spacing: .08em; }
.progress-summary { padding: 1rem; display: flex; gap: 1.5rem; align-items: center; border-bottom: 1px solid #cbd1cc; }
.progress-summary strong { font-size: 1.35rem; }
.reviewer, .blind-meta { margin: 1rem; }
.blind-meta { display: flex; justify-content: space-between; color: #596a64; }
.source-box { max-height: 18rem; margin: 0 1rem; padding: 1rem; overflow: auto; border: 1px solid #cdd4cf; background: #fff; line-height: 1.75; }
.blind-columns { margin: 1rem; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem; }
.blind-columns > article { min-width: 0; padding: 1rem; border: 1px solid #c9d0cb; background: #fff; }
.blind-columns h3 { margin: 0 0 .5rem; }
.blind-columns span[data-state='pass'] { color: #0f766e; }
.blind-columns span[data-state='fail'] { color: #a24c3d; }
.atom-list section { margin-top: .8rem; padding-top: .8rem; border-top: 1px solid #e1e5e2; }
blockquote { margin: .5rem 0; padding: .5rem .75rem; border-left: .2rem solid #d59b55; color: #594733; background: #f8f2e9; }
pre { max-height: 18rem; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
.dimension-grid { margin: 1rem; border: 1px solid #c9d0cb; }
.dimension-grid > div { min-height: 3.7rem; padding: .55rem .75rem; display: grid; grid-template-columns: minmax(9rem, 1fr) repeat(3, auto); gap: .4rem; align-items: center; border-bottom: 1px solid #d9dedb; }
.dimension-grid > div:last-child { border-bottom: 0; }
.dimension-grid button { min-height: 2.2rem; color: #365249; background: transparent; }
.dimension-grid button[data-active='true'] { color: #fff; background: #0f766e; }
.study-actions { padding: 1rem; border-top: 1px solid #cbd1cc; display: flex; justify-content: space-between; gap: 1rem; }
.study-actions .finalize { background: #715735; border-color: #715735; }
.final-report { padding: 1.2rem; }
.final-report h3 { margin: .35rem 0; font-size: 1.6rem; }
.gate-results { margin: 1rem 0; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1px; background: #cbd1cc; }
.gate-results > div { padding: .75rem; display: grid; gap: .25rem; background: #fff; }
.gate-results [data-state='pass'] strong { color: #0f766e; }
.gate-results [data-state='fail'] strong { color: #a24c3d; }
@media (max-width: 980px) {
  .evaluation-toolbar, .blind-columns, .gate-results { grid-template-columns: 1fr; }
  .dimension-grid > div { grid-template-columns: 1fr repeat(3, minmax(0, 1fr)); }
  .study-actions { flex-direction: column; }
}
</style>
