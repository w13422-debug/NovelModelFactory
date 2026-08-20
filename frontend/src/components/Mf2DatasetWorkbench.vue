<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import {
  createSampleRecord,
  decideSampleRecord,
  fetchSampleRecords,
  fetchTrainingDataset,
  fetchTrainingDatasetEligibility,
  fetchTrainingDatasetManifest,
  fetchTrainingDatasets,
  publishTrainingDataset,
  reviseSampleRecord,
  validateTrainingDataset,
  validateTrainingDatasetEligibility,
  type Mf2Eligibility,
  type Mf2EligibilityDiagnostics,
  type Mf2RecordCandidate,
  type Mf2RecordDecision,
  type Mf2SampleRecord,
  type Mf2TrainingDataset,
} from '@/api/datasets'
import { fetchProjectCandidates, type Mf1CandidateSummary } from '@/api/candidates'
import { fetchPartitionPlans, type Mf1PartitionPlan } from '@/api/partitions'
import { fetchProjects, type Mf1Project } from '@/api/projects'

const props = defineProps<{ projectId?: string }>()
const emit = defineEmits<{
  (event: 'busy-change', value: boolean): void
  (event: 'dirty-change', value: boolean): void
}>()

const plans = ref<Mf1PartitionPlan[]>([])
const projects = ref<Mf1Project[]>([])
const selectedProjectId = ref('')
const selectedPlanId = ref('')
const eligibility = ref<Mf2Eligibility | null>(null)
const datasets = ref<Mf2TrainingDataset[]>([])
const selectedDatasetId = ref('')
const selectedDataset = ref<Mf2TrainingDataset | null>(null)
const manifest = ref<Record<string, unknown> | null>(null)
const candidateSelection = ref<Record<string, string[]>>({})
const reviewerRef = ref('local-author')
const decisionReason = ref('人工复核完整 assistant target')
const publishConfirmed = ref(false)
const busy = ref(false)
const dirty = ref(false)
const error = ref('')
const notice = ref('')
let loadVersion = 0

const frozenPlans = computed(() => plans.value.filter((plan) => plan.state === 'frozen'))
const effectiveProjectId = computed(() => props.projectId || selectedProjectId.value)
const records = ref<Mf2SampleRecord[]>([])
const projectCandidates = ref<Mf1CandidateSummary[]>([])
const diagnostics = computed<Mf2EligibilityDiagnostics | null>(() => eligibility.value?.diagnostics ?? null)
const distribution = computed(() => diagnostics.value?.distributions ?? null)
const recordByChunk = computed(() => {
  const map = new Map<string, Mf2SampleRecord>()
  for (const record of records.value) if (record.is_current) map.set(record.chunk_id, record)
  return map
})
const recordCandidates = computed(() => {
  const result: Array<{ chunkId: string; record: Mf2SampleRecord | null; candidates: Mf2RecordCandidate[] }> = []
  const candidatesByChunk = new Map<string, Mf2RecordCandidate[]>()
  for (const candidate of projectCandidates.value) {
    const list = candidatesByChunk.get(candidate.chunk_id) ?? []
    list.push({
      id: candidate.id,
      chunk_id: candidate.chunk_id,
      title: candidate.title,
      atom_kind: candidate.atom_kind,
      binding_status: candidate.binding_status,
      review_state: candidate.review_state,
      is_current: candidate.is_current === true,
    })
    candidatesByChunk.set(candidate.chunk_id, list)
  }
  for (const record of records.value) {
    if (!record.is_current) continue
    const available = candidatesByChunk.get(record.chunk_id) ?? []
    const candidates = available.length ? available : record.candidates ?? []
    result.push({ chunkId: record.chunk_id, record, candidates })
  }
  for (const blocker of eligibility.value?.blockers ?? []) {
    if (blocker.code !== 'sample_record_missing') continue
    const chunkId = typeof blocker.details.chunk_id === 'string' ? blocker.details.chunk_id : ''
    if (chunkId && !recordByChunk.value.has(chunkId) && !result.some((item) => item.chunkId === chunkId)) {
      result.push({ chunkId, record: null, candidates: candidatesByChunk.get(chunkId) ?? [] })
    }
  }
  return result.sort((left, right) => left.chunkId.localeCompare(right.chunkId))
})
const canPublish = computed(
  () => Boolean(eligibility.value?.eligible && selectedPlanId.value && publishConfirmed.value) && !busy.value,
)

function setBusy(value: boolean) {
  busy.value = value
  emit('busy-change', value)
}

function setDirty(value: boolean) {
  dirty.value = value
  emit('dirty-change', value)
}

function shortHash(value: string | null | undefined) {
  return value ? `${value.slice(0, 12)}…${value.slice(-8)}` : '未生成'
}

function statusLabel(metric: { status: 'computed' | 'partial'; findings: unknown[] } | undefined): string {
  if (!metric) return '未计算（不能视为通过）'
  if (metric.status === 'partial') return metric.findings.length ? `部分计算 · ${metric.findings.length} 项问题` : '部分计算（不能视为完整通过）'
  return metric.findings.length ? `发现 ${metric.findings.length} 项问题` : '已计算 · 无发现'
}

function metricClass(metric: { status: 'computed' | 'partial'; findings: unknown[] } | undefined): string {
  if (!metric || metric.status === 'partial') return 'not-computed'
  return metric.findings.length ? 'failed' : 'passed'
}

function reasonText(reason: { code: string; message: string }): string {
  return `${reason.code}：${reason.message}`
}

function candidateEligible(candidate: Mf2RecordCandidate): boolean {
  return candidate.is_current && candidate.review_state === 'accepted' && ['exact_unique', 'manual'].includes(candidate.binding_status)
}

function selectedIds(chunkId: string, fallback: string[] = []): string[] {
  return candidateSelection.value[chunkId] ?? fallback
}

function toggleCandidate(chunkId: string, candidateId: string, checked: boolean, fallback: string[]) {
  const next = new Set(selectedIds(chunkId, fallback))
  if (checked) next.add(candidateId)
  else next.delete(candidateId)
  candidateSelection.value = { ...candidateSelection.value, [chunkId]: [...next] }
  setDirty(true)
}

async function loadProject() {
  const projectId = effectiveProjectId.value
  const version = ++loadVersion
  error.value = ''
  notice.value = ''
  eligibility.value = null
  selectedDataset.value = null
  manifest.value = null
  plans.value = []
    datasets.value = []
    projectCandidates.value = []
  selectedPlanId.value = ''
  selectedDatasetId.value = ''
  candidateSelection.value = {}
  publishConfirmed.value = false
  setDirty(false)
  if (!projectId) return
  setBusy(true)
  try {
    const [nextProjects, nextPlans, nextDatasets, nextRecords, nextCandidates] = await Promise.all([
      props.projectId ? Promise.resolve([]) : fetchProjects(),
      fetchPartitionPlans(projectId),
      fetchTrainingDatasets(projectId),
      fetchSampleRecords(projectId),
      fetchProjectCandidates(projectId),
    ])
    if (version !== loadVersion || projectId !== effectiveProjectId.value) return
    if (!props.projectId) projects.value = nextProjects
    plans.value = nextPlans
    datasets.value = nextDatasets
    records.value = nextRecords
    projectCandidates.value = nextCandidates
    selectedPlanId.value = nextPlans.find((plan) => plan.state === 'frozen')?.id ?? ''
    selectedDatasetId.value = nextDatasets[0]?.id ?? ''
    // Nested refreshes own the same busy gate. Release this initial load before
    // invoking them so their authority reads are not silently skipped.
    setBusy(false)
    if (selectedPlanId.value) await refreshEligibility(false)
    if (selectedDatasetId.value) await loadDataset()
  } catch (reason) {
    if (version === loadVersion) error.value = reason instanceof Error ? reason.message : '读取 MF-2 工作台失败'
  } finally {
    if (version === loadVersion) setBusy(false)
  }
}

async function refreshEligibility(authoritative: boolean) {
  if (!effectiveProjectId.value || !selectedPlanId.value || busy.value) return
  setBusy(true)
  error.value = ''
  notice.value = ''
  try {
    eligibility.value = authoritative
      ? await validateTrainingDatasetEligibility(effectiveProjectId.value, selectedPlanId.value)
      : await fetchTrainingDatasetEligibility(effectiveProjectId.value, selectedPlanId.value)
    publishConfirmed.value = false
    records.value = await fetchSampleRecords(effectiveProjectId.value)
    projectCandidates.value = await fetchProjectCandidates(effectiveProjectId.value)
    candidateSelection.value = {}
    setDirty(false)
    if (authoritative) notice.value = eligibility.value.eligible
      ? '发布前权威校验完成；仍需显式确认不可变发布。'
      : '发布前权威校验发现阻塞，Training Dataset 尚不可发布。'
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '读取 Training Dataset eligibility 失败'
  } finally {
    setBusy(false)
  }
}

async function saveRecord(chunkId: string, record: Mf2SampleRecord | null) {
  if (!effectiveProjectId.value || busy.value) return
  const candidateIds = selectedIds(chunkId, record?.candidate_ids ?? [])
  setBusy(true)
  error.value = ''
  try {
    const saved = record
      ? await reviseSampleRecord(record.id, { expected_revision_no: record.revision_no, candidate_ids: candidateIds })
      : await createSampleRecord(effectiveProjectId.value, { chunk_id: chunkId, candidate_ids: candidateIds })
    notice.value = `${saved.target_items_count === 0 ? '空' : saved.target_items_count + ' 项'}完整 record 已创建为新 revision；尚未获得 human_local 批准。`
    await refreshEligibility(false)
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '保存完整 sample record 失败'
  } finally {
    setBusy(false)
  }
}

async function decide(record: Mf2SampleRecord, decision: Mf2RecordDecision) {
  if (busy.value || !reviewerRef.value.trim()) return
  setBusy(true)
  error.value = ''
  try {
    const saved = await decideSampleRecord(record.id, {
      expected_review_revision: record.review_revision,
      decision,
      reason: decisionReason.value.trim(),
      local_reviewer_ref: reviewerRef.value.trim(),
    })
    notice.value = `record ${saved.id} 已追加 ${decision} 人工决策。`
    await refreshEligibility(false)
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '写入 sample record 人工决策失败'
  } finally {
    setBusy(false)
  }
}

async function publishDataset() {
  if (!canPublish.value) return
  setBusy(true)
  error.value = ''
  try {
    const dataset = await publishTrainingDataset(effectiveProjectId.value, selectedPlanId.value)
    datasets.value = await fetchTrainingDatasets(effectiveProjectId.value)
    selectedDatasetId.value = dataset.id
    publishConfirmed.value = false
    setDirty(false)
    await loadDataset()
    notice.value = `不可变 Training Dataset generation ${dataset.generation_no} 已发布；后续修改只会产生新 generation。`
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '不可变 Training Dataset 发布失败'
  } finally {
    setBusy(false)
  }
}

async function loadDataset() {
  if (!selectedDatasetId.value || busy.value) return
  setBusy(true)
  error.value = ''
  try {
    const id = selectedDatasetId.value
    const [dataset, nextManifest] = await Promise.all([
      fetchTrainingDataset(id),
      fetchTrainingDatasetManifest(id),
    ])
    if (id !== selectedDatasetId.value) return
    selectedDataset.value = dataset
    manifest.value = nextManifest
  } catch (reason) {
    selectedDataset.value = null
    manifest.value = null
    error.value = reason instanceof Error ? reason.message : '读取 Dataset manifest 失败'
  } finally {
    setBusy(false)
  }
}

async function validatePublishedDataset() {
  if (!selectedDataset.value || busy.value) return
  setBusy(true)
  error.value = ''
  try {
    const validation = await validateTrainingDataset(selectedDataset.value.id)
    notice.value = validation.result === 'passed'
      ? '不可变 Dataset root、成员与 split 已重新验证。'
      : `不可变 Dataset 验证失败：${validation.errors.map(reasonText).join('；')}`
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '验证已发布 Dataset 失败'
  } finally {
    setBusy(false)
  }
}

function onPlanChanged() {
  publishConfirmed.value = false
  eligibility.value = null
  void refreshEligibility(false)
}

function flushBeforeClose() {
  return !busy.value && !dirty.value
}

defineExpose({ flushBeforeClose })
watch(() => props.projectId, () => void loadProject(), { immediate: true })
watch(selectedProjectId, () => void loadProject())
</script>

<template>
  <section class="mf2-workbench" aria-label="MF-2 Training Dataset 工作台">
    <header class="mf2-heading">
      <div><span>MF-2 · HUMAN GOLD → IMMUTABLE DATASET</span><h2>完整样本审核与不可变 Training Dataset</h2></div>
      <strong :data-busy="busy">{{ busy ? '处理中' : dirty ? '有未保存选择' : '可安全切换' }}</strong>
    </header>
    <p class="mf2-scope">Gold 权威单位是一个 chunk 的完整 0..N items record；只有 current、逐字绑定已解决、human_local 批准的 record 可以发布。</p>
    <div v-if="!projectId" class="mf2-project-picker">
      <label>Model Factory 项目
        <select v-model="selectedProjectId" :disabled="busy">
          <option value="">请选择项目</option>
          <option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }} · {{ project.id }}</option>
        </select>
      </label>
    </div>
    <p v-if="!effectiveProjectId" class="mf2-empty">请选择一个 Model Factory 项目。</p>
    <template v-else>
      <p v-if="error" class="mf2-message mf2-error" role="alert">{{ error }}</p>
      <p v-if="notice" class="mf2-message mf2-notice">{{ notice }}</p>
      <div class="mf2-toolbar">
        <label>冻结分区计划
          <select v-model="selectedPlanId" :disabled="busy || !frozenPlans.length" @change="onPlanChanged">
            <option v-if="!frozenPlans.length" value="">尚无 frozen plan</option>
            <option v-for="plan in frozenPlans" :key="plan.id" :value="plan.id">generation {{ plan.generation_no }} · {{ plan.id }}</option>
          </select>
        </label>
        <button data-testid="mf2-refresh-eligibility" type="button" :disabled="busy || !selectedPlanId" @click="refreshEligibility(false)">刷新 eligibility</button>
        <button data-testid="mf2-validate-eligibility" type="button" :disabled="busy || !selectedPlanId" @click="refreshEligibility(true)">执行发布前校验</button>
      </div>

      <div v-if="eligibility" class="mf2-summary" :data-eligible="eligibility.eligible">
        <article><span>发布状态</span><strong>{{ eligibility.eligible ? '无阻塞（仍未发布）' : '存在阻塞' }}</strong></article>
          <article><span>完整 records</span><strong>{{ eligibility.records.length }}</strong></article>
          <article><span>合格 / 未批准</span><strong>{{ eligibility.records.filter(item => item.eligible).length }} / {{ eligibility.records.filter(item => !item.eligible).length }}</strong></article>
          <article><span>合法空样本</span><strong>{{ distribution?.empty_sample_count ?? '未计算' }}</strong></article>
      </div>
      <div v-if="eligibility?.blockers.length" class="mf2-blockers"><strong>发布阻塞</strong><ul><li v-for="item in eligibility.blockers" :key="JSON.stringify(item)">{{ reasonText(item) }}</li></ul></div>
      <div v-if="eligibility?.warnings.length" class="mf2-warnings"><strong>警告</strong><ul><li v-for="item in eligibility.warnings" :key="JSON.stringify(item)">{{ reasonText(item) }}</li></ul></div>

      <section v-if="eligibility" class="mf2-qc" aria-label="发布前 QC 摘要">
        <h3>发布 validation / QC 摘要</h3>
        <div class="mf2-qc-grid">
          <article :data-state="metricClass(diagnostics?.work_identity_mapping)"><span>整书 split 隔离</span><strong>{{ statusLabel(diagnostics?.work_identity_mapping) }}</strong></article>
          <article :data-state="distribution ? 'passed' : 'not-computed'"><span>空样本诊断</span><strong>{{ distribution ? `已计算 · ${distribution.empty_sample_count}` : '未计算（不能视为通过）' }}</strong></article>
          <article :data-state="metricClass(diagnostics?.source_hash_duplicates)"><span>重复诊断</span><strong>{{ statusLabel(diagnostics?.source_hash_duplicates) }}</strong></article>
          <article :data-state="metricClass(diagnostics?.alias_edition_mapping)"><span>别名 / 版本映射</span><strong>{{ statusLabel(diagnostics?.alias_edition_mapping) }}</strong></article>
          <article :data-state="metricClass(diagnostics?.chinese_ngram_contamination)"><span>污染诊断</span><strong>{{ statusLabel(diagnostics?.chinese_ngram_contamination) }}</strong></article>
          <article :data-state="metricClass(diagnostics?.quote_chunk_overlap)"><span>引文 / chunk 重叠</span><strong>{{ statusLabel(diagnostics?.quote_chunk_overlap) }}</strong></article>
          <article :data-state="diagnostics ? 'passed' : 'not-computed'"><span>sealed test assignments</span><strong>{{ diagnostics ? `已计算 · ${diagnostics.sealed_test_assignments.items.length} 部 · 未包含 target` : '未计算（不能视为通过）' }}</strong></article>
        </div>
        <div class="mf2-distributions">
          <div><strong>Risk</strong><span v-if="!distribution || Object.keys(distribution.risk).length === 0">未计算或无样本（不能猜测）</span><code v-for="(count, key) in distribution?.risk ?? {}" :key="key">{{ key }}={{ count }}</code></div>
          <div><strong>Atom kind</strong><span v-if="!distribution || Object.keys(distribution.atom_kind).length === 0">未计算或无样本（不能猜测）</span><code v-for="(count, key) in distribution?.atom_kind ?? {}" :key="key">{{ key }}={{ count }}</code></div>
        </div>
        <div v-if="eligibility.records.length" class="mf2-work-splits">
          <strong>整书分配</strong><span v-for="item in eligibility.records" :key="item.record_id">{{ item.work_id }} → {{ item.split }}（{{ item.chunk_id }}）</span>
        </div>
      </section>

      <section v-if="eligibility" class="mf2-records" aria-label="完整 sample record 审核">
        <header><div><strong>按 chunk 建立完整 record</strong><small>不选任何候选即建立合法空 target，但仍必须单独批准。</small></div><label>本地审核者<input v-model="reviewerRef" :disabled="busy" /></label><label>理由<input v-model="decisionReason" :disabled="busy" /></label></header>
        <article v-for="entry in recordCandidates" :key="entry.chunkId" class="mf2-record-card">
          <div class="mf2-record-meta"><strong>{{ entry.chunkId }}</strong><span>{{ entry.record ? `revision ${entry.record.revision_no} · ${entry.record.review_state}` : '缺失完整 record' }}</span><code v-if="entry.record">{{ shortHash(entry.record.target_asset_sha256) }}</code></div>
          <p v-if="entry.record && !entry.record.eligibility.eligible" class="mf2-inline-blocker">{{ entry.record.eligibility.reasons.map(reasonText).join('；') }}</p>
          <div v-if="entry.candidates.length" class="mf2-candidates">
            <label v-for="candidate in entry.candidates" :key="candidate.id" :data-eligible="candidate.eligible">
              <input type="checkbox" :checked="selectedIds(entry.chunkId, entry.record?.candidate_ids ?? []).includes(candidate.id)" :disabled="busy || !candidateEligible(candidate)" @change="toggleCandidate(entry.chunkId, candidate.id, ($event.target as HTMLInputElement).checked, entry.record?.candidate_ids ?? [])" />
              <span>{{ candidate.title || candidate.id }} · {{ candidate.atom_kind }} · {{ candidate.binding_status }}</span>
              <small v-if="!candidateEligible(candidate)">只有 current + accepted + exact_unique/manual 候选可进入 record</small>
            </label>
          </div>
          <p v-else class="mf2-empty-inline">没有可选择候选；可以保存并人工批准空 record。</p>
          <div class="mf2-actions">
            <button :data-testid="entry.record ? 'mf2-revise-record' : 'mf2-create-record'" type="button" :disabled="busy" @click="saveRecord(entry.chunkId, entry.record)">{{ entry.record ? '建立新 revision' : '创建完整 record' }}</button>
            <template v-if="entry.record">
              <button data-testid="mf2-approve-record" type="button" :disabled="busy || !reviewerRef.trim()" @click="decide(entry.record, 'accepted')">人工批准</button>
              <button type="button" :disabled="busy || !reviewerRef.trim()" @click="decide(entry.record, 'rejected')">拒绝</button>
              <button type="button" :disabled="busy || entry.record.review_state !== 'accepted'" @click="decide(entry.record, 'revoked')">撤销批准</button>
            </template>
          </div>
        </article>
      </section>

      <section v-if="eligibility" class="mf2-publish">
        <label><input v-model="publishConfirmed" type="checkbox" :disabled="busy || !eligibility.eligible" @change="setDirty(publishConfirmed)" />我确认发布不可修改的 Training Dataset；后续变化必须创建新 generation。</label>
        <button data-testid="mf2-publish" type="button" :disabled="!canPublish" @click="publishDataset">发布不可变 Dataset</button>
      </section>

      <section class="mf2-datasets" aria-label="已发布 Training Dataset">
        <header><strong>已发布 generations</strong><select v-model="selectedDatasetId" :disabled="busy || !datasets.length" @change="loadDataset"><option v-if="!datasets.length" value="">尚无发布 Dataset</option><option v-for="item in datasets" :key="item.id" :value="item.id">generation {{ item.generation_no }} · {{ item.id }}</option></select></header>
        <template v-if="selectedDataset">
          <div class="mf2-dataset-facts"><span>state {{ selectedDataset.state }}</span><span>members {{ selectedDataset.member_count }}</span><code>root {{ selectedDataset.root_sha256 }}</code><code>manifest {{ selectedDataset.manifest_sha256 }}</code></div>
          <button data-testid="mf2-validate-published" type="button" :disabled="busy" @click="validatePublishedDataset">重新验证 root / members</button>
          <p v-if="selectedDataset.validations.length" :data-result="selectedDataset.validations.at(-1)?.result">validation {{ selectedDataset.validations.at(-1)?.result }} · receipt {{ selectedDataset.validations.at(-1)?.report_sha256 }}</p>
          <details v-if="manifest" open><summary>查看 manifest</summary><pre>{{ JSON.stringify(manifest, null, 2) }}</pre></details>
          <details open><summary>查看成员</summary><ol><li v-for="member in selectedDataset.members" :key="member.sample_id"><code>{{ member.sample_id }}</code> · {{ member.split }} · {{ member.work_id }} / {{ member.chunk_id }}</li></ol></details>
        </template>
      </section>
    </template>
  </section>
</template>

<style scoped>
.mf2-workbench { margin-top: 2.5rem; border: 1px solid #bdc7c1; background: #f7f6f1; }
.mf2-heading { padding: 1.2rem; border-bottom: 1px solid #d3d8d4; display: flex; justify-content: space-between; gap: 1rem; }
.mf2-heading span { color: #0f766e; font: 700 .68rem Consolas, monospace; letter-spacing: .12em; }
.mf2-heading h2 { margin: .35rem 0 0; font: 600 1.35rem Georgia, serif; }
.mf2-heading > strong { color: #587069; font-size: .75rem; }
.mf2-heading > strong[data-busy='true'] { color: #98602e; }
.mf2-scope, .mf2-empty { margin: 0; padding: 1rem 1.2rem; color: #687873; line-height: 1.6; }
.mf2-project-picker, .mf2-toolbar, .mf2-datasets > header, .mf2-records > header { padding: 1rem 1.2rem; border-top: 1px solid #d3d8d4; border-bottom: 1px solid #d3d8d4; display: flex; align-items: end; gap: .75rem; flex-wrap: wrap; }
label { display: grid; gap: .3rem; color: #5e706a; font-size: .75rem; }
input, select, button { min-height: 2.45rem; padding: .5rem .65rem; border: 1px solid #aab7b1; background: #fff; color: #203a33; font: inherit; }
button { cursor: pointer; border-color: #0f766e; color: #0f655e; }
button:disabled { cursor: not-allowed; opacity: .48; }
.mf2-message, .mf2-blockers, .mf2-warnings { margin: 1rem 1.2rem; padding: .85rem; }
.mf2-error, .mf2-blockers { border-left: .25rem solid #b34f42; background: #f5e2dd; color: #793a32; }
.mf2-notice { border-left: .25rem solid #3b9580; background: #e4f1ec; color: #285f51; }
.mf2-warnings { border-left: .25rem solid #bf812f; background: #f5ead5; color: #70501f; }
.mf2-summary { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); }
.mf2-summary article { padding: 1rem 1.2rem; border-right: 1px solid #d3d8d4; display: grid; gap: .35rem; }
.mf2-summary span { color: #71817c; font-size: .72rem; }
.mf2-qc { padding: 1rem 1.2rem; border-top: 1px solid #d3d8d4; }
.mf2-qc-grid { display: grid; grid-template-columns: repeat(5,minmax(0,1fr)); }
.mf2-qc-grid article { padding: .8rem; border: 1px solid #d2d7d3; display: grid; gap: .4rem; }
.mf2-qc-grid article[data-state='passed'] { border-top: .25rem solid #3b9580; }
.mf2-qc-grid article[data-state='failed'] { border-top: .25rem solid #b34f42; }
.mf2-qc-grid article[data-state='not-computed'] { border-top: .25rem solid #bf812f; background: #f5ead5; }
.mf2-qc-grid span { color: #6e7b77; font-size: .7rem; }
.mf2-distributions { margin-top: .8rem; display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); gap: .8rem; }
.mf2-distributions > div, .mf2-work-splits { padding: .8rem; background: #ecefe9; display: flex; flex-wrap: wrap; gap: .55rem; }
.mf2-distributions code { color: #315d52; }
.mf2-work-splits { margin-top: .8rem; flex-direction: column; }
.mf2-record-card { padding: 1rem 1.2rem; border-bottom: 1px solid #d8dcd8; }
.mf2-record-meta { display: flex; align-items: center; gap: .8rem; flex-wrap: wrap; }
.mf2-record-meta span, .mf2-record-meta code { color: #667873; font-size: .72rem; }
.mf2-candidates { margin-top: .8rem; display: grid; gap: .45rem; }
.mf2-candidates label { padding: .55rem; grid-template-columns: auto 1fr; align-items: center; background: #eef1ec; }
.mf2-candidates small { grid-column: 2; color: #9b493e; }
.mf2-inline-blocker, .mf2-empty-inline { color: #8f473c; font-size: .78rem; }
.mf2-actions { margin-top: .8rem; display: flex; gap: .55rem; flex-wrap: wrap; }
.mf2-publish { padding: 1rem 1.2rem; border-top: 1px solid #d3d8d4; display: flex; justify-content: space-between; gap: 1rem; align-items: center; }
.mf2-publish label { grid-template-columns: auto 1fr; align-items: center; }
.mf2-datasets { border-top: 1px solid #bdc7c1; }
.mf2-dataset-facts { padding: 1rem 1.2rem; display: grid; gap: .4rem; }
.mf2-dataset-facts code, pre { overflow-wrap: anywhere; white-space: pre-wrap; }
.mf2-datasets > button, .mf2-datasets > p, .mf2-datasets details { margin: .6rem 1.2rem; }
@media (max-width: 980px) { .mf2-summary, .mf2-qc-grid, .mf2-distributions { grid-template-columns: 1fr; } .mf2-publish { align-items: stretch; flex-direction: column; } }
</style>
