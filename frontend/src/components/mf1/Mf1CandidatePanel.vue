<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'

import type { Mf1SourceWork } from '@/api/projects'
import type { Mf1SourceTree } from '@/api/sources'
import {
  createCandidateRevision,
  decideCandidate,
  fetchCandidate,
  fetchCandidateEvidence,
  fetchProjectCandidates,
  importCandidateAttempt,
  selectCandidateBinding,
  type Mf1CandidateAttempt,
  type Mf1CandidateBindingStatus,
  type Mf1CandidateDecision,
  type Mf1CandidateDetail,
  type Mf1CandidateReviewState,
  type Mf1CandidateSummary,
  type Mf1EvidenceAnchor,
} from '@/api/candidates'
import Mf1EvidencePopover from './Mf1EvidencePopover.vue'

const props = defineProps<{
  projectId: string
  works?: Mf1SourceWork[]
  sourceTree?: Mf1SourceTree | null
  requestedCandidateId?: string
}>()
const emit = defineEmits<{
  'open-evidence': [anchor: Mf1EvidenceAnchor]
  'busy-change': [busy: boolean]
  'dirty-change': [dirty: boolean]
  'load-document': [documentId: string]
}>()

const candidates = ref<Mf1CandidateSummary[]>([])
const importDocumentId = ref('')
const importChunkId = ref('')
const importOrigin = ref<'manual' | 'single_teacher_stub'>('manual')
const importModelRef = ref('')
const importRawResponse = ref('')
const lastImportAttempt = ref<Mf1CandidateAttempt | null>(null)
const selectedCandidateId = ref('')
const detail = ref<Mf1CandidateDetail | null>(null)
const bindingFilter = ref<Mf1CandidateBindingStatus | ''>('')
const reviewFilter = ref<Mf1CandidateReviewState | ''>('')
const selectedBindingOrdinal = ref<number | null>(null)
const payloadDraft = ref('{}')
const payloadBaseline = ref('{}')
const reviewerRef = ref('')
const decisionReason = ref('')
const busy = ref(false)
const error = ref('')
const notice = ref('')

const dirty = computed(() => payloadDraft.value !== payloadBaseline.value)
const canAccept = computed(
  () => detail.value !== null && !busy.value &&
    detail.value.review_state === 'pending' &&
    detail.value.binding_status !== 'not_found' &&
    detail.value.binding_status !== 'exact_ambiguous',
)
const importDocuments = computed(() => {
  const result: Array<{ id: string; label: string }> = []
  const seen = new Set<string>()
  for (const work of props.works ?? []) {
    const documents = work.documents?.length
      ? work.documents
      : work.document_id
        ? [{ id: work.document_id, title: work.title, source_format: work.source_format }]
        : []
    for (const document of documents) {
      const id = document.id ?? document.document_id ?? ''
      if (!id || seen.has(id)) continue
      seen.add(id)
      const title = document.title || work.title || id
      const format = document.source_format || work.source_format
      result.push({ id, label: `${title}${format ? ` · ${format.toUpperCase()}` : ''}` })
    }
  }
  return result
})
const importChunks = computed(() => (props.sourceTree?.chunks ?? [])
  .filter((chunk) => chunk.document_id === importDocumentId.value))
const canImport = computed(() => Boolean(
  props.projectId &&
  importDocuments.value.some((document) => document.id === importDocumentId.value) &&
  importChunks.value.some((chunk) => chunk.id === importChunkId.value) &&
  importRawResponse.value.trim() &&
  (importOrigin.value === 'manual' || importModelRef.value.trim()),
))
const displayedEvidence = computed(() => {
  if (!detail.value) return []
  if (detail.value.evidence.length) return detail.value.evidence
  if (detail.value.binding_status === 'exact_unique' || detail.value.binding_status === 'manual') {
    return detail.value.bindings.slice(0, 1)
  }
  return []
})

watch(busy, (value) => emit('busy-change', value), { immediate: true })
watch(dirty, (value) => emit('dirty-change', value), { immediate: true })

function describeError(reason: unknown, fallback: string): string {
  return reason instanceof Error ? reason.message : fallback
}

function bindingLabel(status: Mf1CandidateBindingStatus): string {
  return {
    exact_unique: '唯一逐字命中',
    exact_ambiguous: '多处逐字命中',
    not_found: '未找到逐字证据',
    manual: '人工绑定',
  }[status]
}

function reviewLabel(state: Mf1CandidateReviewState): string {
  return { pending: '待审核', accepted: '已接受', rejected: '已拒绝' }[state]
}

function pretty(value: unknown): string {
  try {
    return JSON.stringify(value ?? null, null, 2)
  } catch {
    return String(value ?? '')
  }
}

function adoptDetail(next: Mf1CandidateDetail): void {
  detail.value = next
  selectedCandidateId.value = next.id
  payloadBaseline.value = pretty(next.payload)
  payloadDraft.value = payloadBaseline.value
  selectedBindingOrdinal.value = next.binding_status === 'exact_unique'
    ? next.bindings[0]?.binding_ordinal ?? null
    : null
  candidates.value = candidates.value.map((item) => item.id === next.id ? { ...item, ...next } : item)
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

async function refresh(): Promise<void> {
  if (!props.projectId) return
  const loaded = await run(
    () => fetchProjectCandidates(props.projectId, {
      binding_status: bindingFilter.value,
      review_state: reviewFilter.value,
    }),
    '无法读取候选列表',
  )
  if (!loaded) return
  candidates.value = loaded
  if (selectedCandidateId.value && !loaded.some((item) => item.id === selectedCandidateId.value)) {
    selectedCandidateId.value = ''
    detail.value = null
    payloadBaseline.value = '{}'
    payloadDraft.value = '{}'
  }
}

async function submitImport(): Promise<void> {
  if (!canImport.value) return
  const imported = await run(
    () => importCandidateAttempt(props.projectId, {
      document_id: importDocumentId.value.trim(),
      chunk_id: importChunkId.value.trim(),
      origin: importOrigin.value,
      model_ref: importModelRef.value.trim(),
      raw_response: importRawResponse.value,
    }),
    '无法导入原始候选输出',
  )
  if (!imported) return
  lastImportAttempt.value = imported.attempt
  if (imported.attempt.state === 'parse_failed') {
    notice.value = `原始输出已保存，但解析失败：${imported.attempt.parse_error_code ?? 'unknown'}`
    return
  }

  bindingFilter.value = ''
  reviewFilter.value = ''
  await refresh()
  const first = imported.candidates[0]
  if (first) await selectCandidate(first.id)
  notice.value = first
    ? `导入完成，已打开首条候选（共 ${imported.candidates.length} 条）。`
    : '导入完成，本次响应没有产生候选。'
}

function changeImportDocument(): void {
  importChunkId.value = ''
  if (importDocumentId.value) emit('load-document', importDocumentId.value)
}

async function selectCandidate(candidateId: string): Promise<void> {
  if (dirty.value || busy.value) return
  const result = await run(async () => {
    const [candidate, evidence] = await Promise.all([
      fetchCandidate(candidateId),
      fetchCandidateEvidence(candidateId),
    ])
    return {
      candidate: {
        ...candidate,
        evidence: evidence.map((anchor) => anchor.document_id
          ? anchor
          : { ...anchor, document_id: candidate.document_id }),
      },
    }
  }, '无法读取候选详情')
  if (result) adoptDetail(result.candidate)
}

async function submitBindingSelection(): Promise<void> {
  if (!detail.value || selectedBindingOrdinal.value === null) return
  const current = detail.value
  const ordinal = selectedBindingOrdinal.value
  const saved = await run(
    () => selectCandidateBinding(current.id, current.revision_no, ordinal),
    '无法保存人工绑定',
  )
  if (!saved) return
  adoptDetail(saved)
  notice.value = '已提交人工消歧 revision。'
}

async function saveManualRevision(): Promise<void> {
  if (!detail.value || !dirty.value) return
  let payload: unknown
  try {
    payload = JSON.parse(payloadDraft.value)
  } catch {
    error.value = '修订 payload 必须是有效 JSON。'
    return
  }
  if (!payload || Array.isArray(payload) || typeof payload !== 'object') {
    error.value = '修订 payload 必须是 JSON 对象。'
    return
  }
  const current = detail.value
  const saved = await run(
    () => createCandidateRevision(current.id, current.revision_no, payload as Record<string, unknown>),
    '无法保存候选 revision',
  )
  if (!saved) return
  adoptDetail(saved)
  notice.value = `已保存候选 revision ${saved.revision_no}。`
}

async function submitDecision(decision: Mf1CandidateDecision): Promise<void> {
  if (!detail.value || !reviewerRef.value.trim() || dirty.value) return
  if (decision === 'accepted' && !canAccept.value) return
  const current = detail.value
  const saved = await run(
    () => decideCandidate(
      current.id,
      current.review_revision,
      decision,
      decisionReason.value.trim(),
      reviewerRef.value.trim(),
    ),
    '无法保存审核决策',
  )
  if (!saved) return
  adoptDetail(saved)
  decisionReason.value = ''
  notice.value = decision === 'accepted' ? '候选已接受。' : decision === 'rejected' ? '候选已拒绝。' : '审核决策已撤销。'
}

watch(
  () => props.projectId,
  async () => {
    candidates.value = []
    selectedCandidateId.value = ''
    detail.value = null
    payloadBaseline.value = '{}'
    payloadDraft.value = '{}'
    error.value = ''
    notice.value = ''
    if (props.projectId) await refresh()
  },
)

onMounted(async () => {
  if (props.projectId) await refresh()
  if (props.requestedCandidateId) await selectCandidate(props.requestedCandidateId)
})
</script>

<template>
  <section class="candidate-panel" aria-label="MF-1B 原子候选审核">
    <header class="panel-heading">
      <div><span class="eyebrow">MF-1B · CANDIDATE REVIEW</span><h3>原子候选绑定与人工权威审核</h3></div>
      <button type="button" :disabled="busy || !projectId || dirty" @click="refresh">刷新候选</button>
    </header>

    <p v-if="!projectId" class="empty">先选择项目，再查看该项目的原子候选。</p>
    <template v-else>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <p v-if="notice" class="notice" role="status">{{ notice }}</p>
      <section class="import-panel" aria-label="导入原始候选输出">
        <header><div><strong>导入原始输出</strong><small>单次人工粘贴或单教师 stub；后端负责 schema 解析与逐字绑定。</small></div></header>
        <div class="import-fields">
          <label>Document<select v-model="importDocumentId" :disabled="busy || !importDocuments.length" @change="changeImportDocument"><option value="">选择已提交文档</option><option v-for="document in importDocuments" :key="document.id" :value="document.id">{{ document.label }}</option></select></label>
          <label>Chunk<select v-model="importChunkId" :disabled="busy || !importDocumentId || !importChunks.length"><option value="">选择 source chunk</option><option v-for="chunk in importChunks" :key="chunk.id" :value="chunk.id">#{{ chunk.ordinal }} [{{ chunk.char_start }}, {{ chunk.char_end }})</option></select></label>
          <label>来源<select v-model="importOrigin" :disabled="busy"><option value="manual">manual</option><option value="single_teacher_stub">single_teacher_stub</option></select></label>
          <label>Model ref<input v-model="importModelRef" placeholder="single_teacher_stub 时必填" :disabled="busy" /></label>
        </div>
        <p v-if="!importDocuments.length" class="empty">先回来源页提交/选择文档，再导入原始输出。</p>
        <p v-else-if="importDocumentId && !importChunks.length" class="empty">所选文档尚无可用 source chunk，请先载入该文档。</p>
        <label class="raw-input">Raw response<textarea v-model="importRawResponse" rows="8" spellcheck="false" placeholder='{"schema":"book-atom-candidate/v1","items":[]}' :disabled="busy" /></label>
        <div class="import-actions">
          <span v-if="importOrigin === 'single_teacher_stub' && !importModelRef.trim()">单教师 stub 必须记录 model_ref。</span>
          <button type="button" class="primary" :disabled="busy || !canImport" @click="submitImport">导入并解析</button>
        </div>
        <div v-if="lastImportAttempt" class="attempt-result" :data-state="lastImportAttempt.state">
          <strong>Attempt {{ lastImportAttempt.id }} · {{ lastImportAttempt.state }}</strong>
          <template v-if="lastImportAttempt.state === 'parse_failed'">
            <span>{{ lastImportAttempt.parse_error_code ?? 'unknown' }}</span>
            <pre>{{ pretty(lastImportAttempt.parse_error) }}</pre>
          </template>
        </div>
      </section>
      <div class="filters" aria-label="候选筛选">
        <label>绑定状态<select v-model="bindingFilter" :disabled="busy || dirty" @change="refresh"><option value="">全部</option><option value="exact_unique">唯一命中</option><option value="exact_ambiguous">多处命中</option><option value="not_found">未找到</option><option value="manual">人工绑定</option></select></label>
        <label>审核状态<select v-model="reviewFilter" :disabled="busy || dirty" @change="refresh"><option value="">全部</option><option value="pending">待审核</option><option value="accepted">已接受</option><option value="rejected">已拒绝</option></select></label>
        <span>{{ candidates.length }} 条</span>
      </div>

      <div class="review-grid">
        <aside class="candidate-list" aria-label="候选列表">
          <button
            v-for="candidate in candidates"
            :key="candidate.id"
            type="button"
            :class="{ active: candidate.id === selectedCandidateId }"
            :disabled="busy || dirty"
            @click="selectCandidate(candidate.id)"
          >
            <strong>{{ candidate.title || `候选 #${candidate.ordinal}` }}</strong>
            <small>{{ candidate.atom_kind || 'unknown' }} · rev {{ candidate.revision_no }}</small>
            <span :data-binding="candidate.binding_status">{{ bindingLabel(candidate.binding_status) }}</span>
            <em>{{ reviewLabel(candidate.review_state) }}</em>
          </button>
          <p v-if="!candidates.length" class="empty">当前筛选下没有候选。</p>
        </aside>

        <main class="candidate-detail">
          <p v-if="!detail" class="empty">从左侧选择候选，查看 raw / parsed / bound 三层证据。</p>
          <template v-else>
            <header class="detail-heading">
              <div><strong>{{ detail.title || detail.id }}</strong><small>{{ detail.id }} · review revision {{ detail.review_revision }}</small></div>
              <div class="status-stack"><span>{{ bindingLabel(detail.binding_status) }}</span><em>{{ reviewLabel(detail.review_state) }}</em></div>
            </header>

            <div class="layers">
              <details open>
                <summary>RAW · {{ detail.attempt?.state ?? 'unknown' }}</summary>
                <pre>{{ detail.attempt?.raw_response || '后端未投影 raw response' }}</pre>
                <p v-if="detail.attempt?.parse_error_code" class="error">{{ detail.attempt.parse_error_code }}</p>
              </details>
              <details>
                <summary>PARSED · book-atom-candidate/v1</summary>
                <pre>{{ pretty(detail.attempt?.parsed_response ?? detail.payload) }}</pre>
              </details>
              <details open>
                <summary>BOUND · {{ bindingLabel(detail.binding_status) }}</summary>
                <p v-if="detail.binding_status === 'not_found'" class="binding-warning">没有逐字证据，不能接受；可拒绝或先创建有效人工 revision。</p>
                <fieldset v-else-if="detail.binding_status === 'exact_ambiguous'" class="binding-options">
                  <legend>选择唯一权威原文位置</legend>
                  <label v-for="anchor in detail.bindings" :key="anchor.binding_ordinal ?? `${anchor.paragraph_id}-${anchor.char_start}`">
                    <input v-model="selectedBindingOrdinal" type="radio" name="binding" :value="anchor.binding_ordinal" :disabled="busy" />
                    <span><strong>#{{ anchor.binding_ordinal }} · {{ anchor.paragraph_id }}</strong><small>[{{ anchor.char_start }}, {{ anchor.char_end }})</small><q>{{ anchor.source_quote }}</q></span>
                  </label>
                  <button type="button" class="primary" :disabled="busy || selectedBindingOrdinal === null" @click="submitBindingSelection">提交人工消歧 revision</button>
                </fieldset>
                <Mf1EvidencePopover :evidence="displayedEvidence" trigger-text="查看已绑定原文" @open-evidence="emit('open-evidence', $event)" />
              </details>
            </div>

            <section class="revision-editor">
              <header><div><strong>人工 revision payload</strong><small>修改后生成 lineage 新节点，不覆盖旧 revision。</small></div><span v-if="dirty">未保存</span></header>
              <textarea v-model="payloadDraft" rows="14" spellcheck="false" :disabled="busy" />
              <div class="editor-actions"><button type="button" :disabled="busy || !dirty" @click="payloadDraft = payloadBaseline">放弃修改</button><button type="button" class="primary" :disabled="busy || !dirty" @click="saveManualRevision">保存新 revision</button></div>
            </section>

            <section class="decision-panel">
              <label>本地审核人<input v-model="reviewerRef" maxlength="120" placeholder="必填，例如 local-editor" :disabled="busy" /></label>
              <label>理由<input v-model="decisionReason" maxlength="1000" placeholder="可选审核理由" :disabled="busy" /></label>
              <div class="decision-actions">
                <button type="button" :disabled="busy || dirty || !reviewerRef.trim() || detail.review_state !== 'pending'" @click="submitDecision('rejected')">拒绝</button>
                <button type="button" class="primary" :disabled="!canAccept || dirty || !reviewerRef.trim()" @click="submitDecision('accepted')">接受</button>
                <button type="button" class="revoke" :disabled="busy || dirty || !reviewerRef.trim() || !['accepted', 'rejected'].includes(detail.review_state)" @click="submitDecision('revoked')">撤销决策</button>
              </div>
            </section>

            <section class="lineage">
              <h4>Revision lineage</h4>
              <ol><li v-for="revision in detail.lineage" :key="revision.id"><strong>rev {{ revision.revision_no }}</strong><code>{{ revision.id }}</code><span>{{ bindingLabel(revision.binding_status) }} · {{ reviewLabel(revision.review_state) }}</span></li></ol>
              <p v-if="!detail.lineage.length" class="empty">后端尚未投影 lineage。</p>
              <h4>Decision history</h4>
              <ol><li v-for="decision in detail.decisions" :key="decision.id"><strong>{{ decision.decision }}</strong><code>review rev {{ decision.expected_review_revision }}</code><span>{{ decision.local_reviewer_ref }} · {{ decision.reason || '无理由' }}</span></li></ol>
            </section>
          </template>
        </main>
      </div>
    </template>
  </section>
</template>

<style scoped>
.candidate-panel { display: grid; gap: 12px; min-width: 0; color: #253639; }
.panel-heading, .filters, .detail-heading, .revision-editor > header, .editor-actions, .decision-actions, .import-panel > header, .import-actions { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.panel-heading h3 { margin: 3px 0 0; font-size: 17px; }.eyebrow { color: #0f766e; font-size: 11px; font-weight: 700; letter-spacing: .09em; }
button, input, select, textarea { font: inherit; }button { border: 1px solid #bed0cc; border-radius: 6px; padding: 7px 10px; background: #fff; color: #253639; cursor: pointer; }button:disabled { opacity: .55; cursor: not-allowed; }.primary { border-color: #0f766e; background: #0f766e; color: #fff; }.revoke { border-color: #d59b55; color: #8a4b08; }
.error, .notice, .binding-warning { margin: 0; border-radius: 6px; padding: 8px 10px; font-size: 12px; }.error { border: 1px solid #fecaca; background: #fef2f2; color: #991b1b; }.notice { border: 1px solid #bfe5d8; background: #f0fdf8; color: #166534; }.binding-warning { border-left: 3px solid #dc2626; background: #fef2f2; color: #991b1b; }
.filters { justify-content: flex-start; border-top: 1px solid #dfebe7; padding-top: 11px; }.filters label, .decision-panel label { display: grid; gap: 4px; color: #596a6d; font-size: 12px; }.filters select, .decision-panel input { min-width: 150px; border: 1px solid #cbd5d6; border-radius: 6px; padding: 7px; background: #fff; }.filters > span { margin-left: auto; color: #657478; font-size: 12px; }
.import-panel { display: grid; gap: 9px; border: 1px solid #dce7e5; border-radius: 8px; padding: 11px; background: #f8fbfa; }.import-panel header div { display: grid; gap: 2px; }.import-panel header small, .import-actions span { color: #657478; font-size: 11px; }.import-fields { display: grid; grid-template-columns: repeat(4, minmax(120px, 1fr)); gap: 8px; }.import-fields label, .raw-input { display: grid; gap: 4px; color: #596a6d; font-size: 12px; }.import-fields input, .import-fields select, .raw-input textarea { min-width: 0; box-sizing: border-box; border: 1px solid #cbd5d6; border-radius: 6px; padding: 7px; background: #fff; }.raw-input textarea { width: 100%; resize: vertical; font: 12px ui-monospace, Consolas, monospace; }.import-actions { justify-content: flex-end; }.attempt-result { display: grid; gap: 5px; border-left: 3px solid #0f766e; padding: 7px 9px; background: #ecfdf5; font-size: 12px; overflow-wrap: anywhere; }.attempt-result[data-state='parse_failed'] { border-left-color: #dc2626; background: #fef2f2; color: #991b1b; }.attempt-result pre { max-height: 160px; overflow: auto; margin: 0; white-space: pre-wrap; font: 11px ui-monospace, Consolas, monospace; }
.review-grid { display: grid; grid-template-columns: minmax(190px, .28fr) minmax(0, 1fr); min-height: 520px; border: 1px solid #dce7e5; }.candidate-list { max-height: 760px; overflow: auto; border-right: 1px solid #dce7e5; background: #f8fbfa; }.candidate-list > button { display: grid; width: 100%; gap: 4px; border: 0; border-bottom: 1px solid #dce7e5; border-radius: 0; padding: 10px; text-align: left; }.candidate-list > button.active { border-left: 3px solid #0f766e; background: #ecfdf5; }.candidate-list small, .candidate-list span, .candidate-list em { color: #657478; font-size: 11px; font-style: normal; }.candidate-list span[data-binding='not_found'] { color: #b42318; }.candidate-list span[data-binding='exact_ambiguous'] { color: #a16207; }
.candidate-detail { min-width: 0; max-height: 760px; overflow: auto; }.candidate-detail > .empty { padding: 20px; }.detail-heading { position: sticky; top: 0; z-index: 2; border-bottom: 1px solid #dce7e5; padding: 10px 12px; background: #e9ece7; }.detail-heading > div:first-child { display: grid; gap: 3px; min-width: 0; }.detail-heading small { color: #657478; overflow-wrap: anywhere; }.status-stack { display: grid; gap: 2px; text-align: right; font-size: 12px; }.status-stack em { color: #0f766e; font-style: normal; }
.layers, .revision-editor, .decision-panel, .lineage { display: grid; gap: 9px; border-bottom: 1px solid #dce7e5; padding: 12px; }.layers details { border: 1px solid #dce7e5; border-radius: 6px; padding: 8px; }.layers summary { color: #0f766e; font-weight: 700; cursor: pointer; }.layers pre { max-height: 230px; overflow: auto; margin: 8px 0 0; padding: 8px; background: #f6f8f7; white-space: pre-wrap; overflow-wrap: anywhere; font: 11px ui-monospace, Consolas, monospace; }.binding-options { display: grid; gap: 8px; margin: 8px 0; border: 0; padding: 0; }.binding-options legend { margin-bottom: 7px; font-weight: 700; }.binding-options label { display: grid; grid-template-columns: auto 1fr; gap: 8px; border: 1px solid #dce7e5; border-radius: 6px; padding: 8px; cursor: pointer; }.binding-options label > span { display: grid; gap: 3px; }.binding-options small { color: #657478; }.binding-options q { font-family: Georgia, 'Songti SC', serif; line-height: 1.65; }
.revision-editor textarea { width: 100%; min-width: 0; box-sizing: border-box; resize: vertical; border: 1px solid #cbd5d6; border-radius: 6px; padding: 9px; font: 12px ui-monospace, Consolas, monospace; }.revision-editor header div { display: grid; gap: 2px; }.revision-editor header small { color: #657478; }.revision-editor header > span { color: #a16207; font-size: 12px; }.editor-actions { justify-content: flex-end; }
.decision-panel { grid-template-columns: minmax(150px, .45fr) minmax(180px, 1fr); }.decision-actions { grid-column: 1 / -1; justify-content: flex-end; }.lineage h4 { margin: 0; font-size: 13px; }.lineage ol { display: grid; gap: 5px; margin: 0; padding: 0; list-style: none; }.lineage li { display: grid; grid-template-columns: 60px minmax(100px, .7fr) minmax(120px, 1fr); gap: 8px; border-bottom: 1px solid #edf2f0; padding: 5px 0; font-size: 11px; }.lineage code { overflow-wrap: anywhere; color: #657478; }.empty { margin: 0; color: #657478; font-size: 13px; }
@media (max-width: 800px) { .review-grid { grid-template-columns: 1fr; }.candidate-list { max-height: 250px; border-right: 0; border-bottom: 1px solid #dce7e5; }.candidate-detail { max-height: none; }.filters, .panel-heading { align-items: stretch; flex-direction: column; }.filters > span { margin-left: 0; }.import-fields { grid-template-columns: 1fr; }.decision-panel { grid-template-columns: 1fr; }.decision-actions { grid-column: auto; flex-wrap: wrap; }.lineage li { grid-template-columns: 1fr; } }
</style>
