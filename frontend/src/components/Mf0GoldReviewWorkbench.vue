<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import type { Mf0SelectionGeneration } from '@/api/system'
import {
  Mf0ApiError,
  approveGoldRecord,
  deleteGoldChunk,
  fetchGoldChunk,
  fetchGoldOverview,
  freezeGoldGeneration,
  restoreGoldChunk,
  saveGoldRecord,
  type GoldChunkDetail,
  type GoldChunkState,
  type GoldItemDraft,
  type GoldOverview,
  type GoldParagraph,
  type GoldSubjectRole,
} from '@/api/gold'
import { utf16OffsetToCodePoint } from '@/lib/unicodeOffsets'

const props = defineProps<{ generations: Mf0SelectionGeneration[] }>()

const criticalKinds = new Set([
  'decision',
  'promise',
  'concealment',
  'setup',
  'foreshadow',
  'payoff',
  'relationship_change',
  'hook',
  'climax',
])
const atomKinds: Array<{ value: GoldItemDraft['atom_kind']; label: string }> = [
  { value: 'dialogue', label: '对话' },
  { value: 'character_voice', label: '人物语气' },
  { value: 'action', label: '行动' },
  { value: 'signature_action', label: '标志动作' },
  { value: 'decision', label: '决定' },
  { value: 'promise', label: '承诺' },
  { value: 'concealment', label: '隐瞒' },
  { value: 'inner_monologue', label: '内心活动' },
  { value: 'emotion', label: '情绪' },
  { value: 'relationship_change', label: '关系变化' },
  { value: 'conflict', label: '冲突' },
  { value: 'setup', label: '铺垫' },
  { value: 'foreshadow', label: '伏笔' },
  { value: 'payoff', label: '回收' },
  { value: 'suspense', label: '悬念' },
  { value: 'hook', label: '钩子' },
  { value: 'climax', label: '高潮' },
  { value: 'rhythm', label: '节奏' },
  { value: 'description', label: '描写' },
  { value: 'scene_turn', label: '场景转折' },
  { value: 'other', label: '其他' },
]
const subjectRoles: Array<{ value: GoldSubjectRole; label: string }> = [
  { value: 'speaker', label: '说话者' },
  { value: 'actor', label: '行动者' },
  { value: 'target', label: '目标' },
  { value: 'observer', label: '观察者' },
]

const selectedGenerationId = ref('')
const selectedChunkId = ref('')
const filterState = ref<'all' | GoldChunkState>('all')
const overview = ref<GoldOverview | null>(null)
const detail = ref<GoldChunkDetail | null>(null)
const items = ref<GoldItemDraft[]>([])
const savedItemsFingerprint = ref(fingerprintItems([]))
const activeItemIndex = ref(-1)
const busy = ref(false)
const loadingChunk = ref(false)
const error = ref('')
const notice = ref('')
const emptyApprovalConfirmed = ref(false)
const reviewerRef = ref(loadReviewerRef())
const autoAdvanceAfterApproval = ref(loadAutoAdvancePreference())
const lifecycleReason = ref('')

const currentGenerations = computed(() =>
  props.generations.filter((generation) => generation.contract_status === 'current'),
)
const visibleChunks = computed(() => {
  const chunks =
    filterState.value === 'deleted'
      ? (overview.value?.deleted_chunks ?? [])
      : (overview.value?.chunks ?? [])
  if (filterState.value === 'deleted') return chunks
  return filterState.value === 'all'
    ? chunks
    : chunks.filter((chunk) => chunk.state === filterState.value)
})
const expectedRevision = computed(() => detail.value?.current_record?.revision ?? 0)
const isCurrentChunkDeleted = computed(() => detail.value?.lifecycle.state === 'deleted')
const isDirty = computed(
  () => Boolean(detail.value) && fingerprintItems(items.value) !== savedItemsFingerprint.value,
)
const canSave = computed(
  () =>
    Boolean(detail.value) &&
    !isCurrentChunkDeleted.value &&
    (detail.value?.current_record === null || isDirty.value) &&
    !busy.value &&
    items.value.every(
      (item) =>
        item.title.trim() &&
        item.observation.trim() &&
        item.model_quote.length > 0 &&
        item.paragraph_id &&
        item.paragraph_offset_start >= 0 &&
        (!criticalKinds.has(item.atom_kind) ||
          item.importance === 'critical' ||
          item.importance_reason.trim()),
    ),
)
const canSaveAndApprove = computed(() => {
  const record = detail.value?.current_record
  if (
    !detail.value ||
    isCurrentChunkDeleted.value ||
    record?.state === 'approved' ||
    !reviewerRef.value.trim()
  ) {
    return false
  }
  if (!items.value.length && !emptyApprovalConfirmed.value) return false
  if (record?.state === 'draft' && !isDirty.value) return !busy.value && !loadingChunk.value
  return canSave.value && !loadingChunk.value
})

function loadReviewerRef(): string {
  try {
    return window.localStorage.getItem('mf0-gold-reviewer-ref') ?? 'local-author'
  } catch {
    return 'local-author'
  }
}

function rememberReviewerRef() {
  try {
    window.localStorage.setItem('mf0-gold-reviewer-ref', reviewerRef.value.trim())
  } catch {
    // A read-only browser storage policy must not block local Gold review.
  }
}

function loadAutoAdvancePreference(): boolean {
  try {
    return window.localStorage.getItem('mf0-gold-auto-advance') !== 'false'
  } catch {
    return true
  }
}

function rememberAutoAdvancePreference() {
  try {
    window.localStorage.setItem(
      'mf0-gold-auto-advance',
      autoAdvanceAfterApproval.value ? 'true' : 'false',
    )
  } catch {
    // The review workflow remains usable when browser storage is read-only.
  }
}

function describeError(reason: unknown, fallback: string): string {
  if (reason instanceof Mf0ApiError) {
    const request = reason.requestId ? ` · request ${reason.requestId}` : ''
    const details = describeErrorDetails(reason.details)
    return `${reason.message}（${reason.code}${request}）${details ? ` · ${details}` : ''}`
  }
  return reason instanceof Error ? reason.message : fallback
}

function describeErrorDetails(details: unknown): string {
  if (!details || typeof details !== 'object') return ''
  const issues = (details as { issues?: unknown }).issues
  if (Array.isArray(issues)) {
    return issues
      .map((issue) => {
        if (!issue || typeof issue !== 'object') return ''
        const value = issue as { location?: unknown; message?: unknown }
        const location = Array.isArray(value.location) ? value.location.join('.') : ''
        const message = typeof value.message === 'string' ? value.message : ''
        return [location, message].filter(Boolean).join('：')
      })
      .filter(Boolean)
      .join('；')
  }
  try {
    return JSON.stringify(details)
  } catch {
    return ''
  }
}

function freshItem(paragraph?: GoldParagraph): GoldItemDraft {
  return {
    atom_kind: 'other',
    title: '',
    observation: '',
    interpretation: '',
    applicability: '',
    limitations: '',
    model_quote: '',
    paragraph_id: paragraph?.paragraph_id ?? '',
    paragraph_offset_start: 0,
    subject_mentions: [],
    observation_confidence: 'confirmed',
    interpretation_confidence: 'inferred',
    importance: 'normal',
    importance_reason: '',
  }
}

function cloneItems(source: GoldItemDraft[] | undefined): GoldItemDraft[] {
  return source ? JSON.parse(JSON.stringify(source)) : []
}

function fingerprintItems(source: GoldItemDraft[]): string {
  return JSON.stringify(source)
}

function adoptDetail(nextDetail: GoldChunkDetail) {
  detail.value = nextDetail
  items.value = cloneItems(nextDetail.current_record?.items)
  savedItemsFingerprint.value = fingerprintItems(items.value)
  activeItemIndex.value = items.value.length ? 0 : -1
  emptyApprovalConfirmed.value = false
  lifecycleReason.value = ''
}

function clearDetail() {
  detail.value = null
  items.value = []
  savedItemsFingerprint.value = fingerprintItems([])
  activeItemIndex.value = -1
  emptyApprovalConfirmed.value = false
  lifecycleReason.value = ''
}

function confirmDiscardDirty(message: string): boolean {
  return !isDirty.value || window.confirm(message)
}

async function loadOverview(preferredChunkId = '', discardConfirmed = false) {
  if (
    !discardConfirmed &&
    !confirmDiscardDirty('当前 Gold record 有未保存修改。确认丢弃修改并刷新吗？')
  ) {
    return
  }
  if (!selectedGenerationId.value) {
    overview.value = null
    clearDetail()
    return
  }
  busy.value = true
  error.value = ''
  try {
    overview.value = await fetchGoldOverview(selectedGenerationId.value)
    const target =
      overview.value.chunks.find((chunk) => chunk.chunk_id === preferredChunkId) ??
      overview.value.chunks.find((chunk) => chunk.state !== 'approved') ??
      overview.value.chunks[0]
    if (target) await selectChunk(target.chunk_id, true)
  } catch (reason) {
    overview.value = null
    clearDetail()
    error.value = describeError(reason, '无法读取 Gold 审核进度')
  } finally {
    busy.value = false
  }
}

async function selectChunk(chunkId: string, discardConfirmed = false) {
  if (!selectedGenerationId.value || loadingChunk.value) return false
  if (chunkId === selectedChunkId.value && detail.value && !discardConfirmed) return true
  if (
    !discardConfirmed &&
    !confirmDiscardDirty('当前 Gold record 有未保存修改。确认丢弃修改并切换 chunk 吗？')
  ) {
    return false
  }
  loadingChunk.value = true
  error.value = ''
  notice.value = ''
  try {
    const nextDetail = await fetchGoldChunk(selectedGenerationId.value, chunkId)
    selectedChunkId.value = chunkId
    adoptDetail(nextDetail)
    return true
  } catch (reason) {
    error.value = describeError(reason, '无法读取 chunk 原文与 Gold revision')
    return false
  } finally {
    loadingChunk.value = false
  }
}

function addItem() {
  const paragraph = detail.value?.chunk.paragraphs[0]
  items.value.push(freshItem(paragraph))
  activeItemIndex.value = items.value.length - 1
  emptyApprovalConfirmed.value = false
}

function removeItem(index: number) {
  items.value.splice(index, 1)
  activeItemIndex.value = Math.min(items.value.length - 1, activeItemIndex.value)
  emptyApprovalConfirmed.value = false
}

function addSubject(index: number) {
  items.value[index].subject_mentions.push({ name: '', role: 'actor' })
}

function onAtomKindChanged(item: GoldItemDraft) {
  if (criticalKinds.has(item.atom_kind)) item.importance = 'critical'
}

function useWholeParagraph(index: number, paragraph: GoldParagraph) {
  const item = items.value[index]
  if (!item) return
  item.paragraph_id = paragraph.paragraph_id
  item.paragraph_offset_start = 0
  item.model_quote = paragraph.text
}

function captureParagraphSelection(paragraph: GoldParagraph, event: MouseEvent) {
  if (isCurrentChunkDeleted.value || loadingChunk.value) return
  const item = items.value[activeItemIndex.value]
  const element = event.currentTarget as HTMLElement | null
  const selection = window.getSelection()
  if (!item || !element || !selection || selection.rangeCount !== 1 || selection.isCollapsed) return
  const range = selection.getRangeAt(0)
  if (!element.contains(range.startContainer) || !element.contains(range.endContainer)) return
  const prefixRange = document.createRange()
  prefixRange.selectNodeContents(element)
  prefixRange.setEnd(range.startContainer, range.startOffset)
  const quote = range.toString()
  if (!quote) return
  const prefixText = prefixRange.toString()
  item.paragraph_id = paragraph.paragraph_id
  item.paragraph_offset_start = utf16OffsetToCodePoint(paragraph.text, prefixText.length)
  item.model_quote = quote
  selection.removeAllRanges()
}

async function saveRevision() {
  if (!canSave.value || !detail.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  let nextDetail: GoldChunkDetail
  try {
    nextDetail = await saveGoldRecord(
      selectedGenerationId.value,
      detail.value.chunk.chunk_id,
      expectedRevision.value,
      items.value,
    )
  } catch (reason) {
    error.value = describeError(reason, '保存 Gold revision 失败')
    busy.value = false
    return
  }
  adoptDetail(nextDetail)
  notice.value = `已创建 revision ${nextDetail.current_record?.revision}；尚未获得人工批准。`
  await refreshOverviewAfterMutation()
  busy.value = false
}

async function saveAndApproveCurrentRecord() {
  if (!canSaveAndApprove.value || !detail.value) return
  const emptyTarget = items.value.length === 0
  if (
    !emptyTarget &&
    !window.confirm('确认保存当前完整 record，并立即以本地人工权威批准？')
  ) {
    return
  }
  busy.value = true
  error.value = ''
  notice.value = ''
  let workingDetail = detail.value
  const needsSave = workingDetail.current_record === null || isDirty.value
  if (needsSave) {
    try {
      workingDetail = await saveGoldRecord(
        selectedGenerationId.value,
        workingDetail.chunk.chunk_id,
        expectedRevision.value,
        items.value,
      )
      adoptDetail(workingDetail)
    } catch (reason) {
      error.value = describeError(reason, '保存 Gold revision 失败')
      busy.value = false
      return
    }
  }
  const record = workingDetail.current_record
  if (!record || record.state !== 'draft') {
    error.value = '当前 Gold revision 不是可批准的最新草稿，请刷新后重试。'
    busy.value = false
    return
  }
  try {
    rememberReviewerRef()
    const approved = await approveGoldRecord(
      selectedGenerationId.value,
      record.record_id,
      reviewerRef.value.trim(),
      emptyTarget,
    )
    adoptDetail(approved)
  } catch (reason) {
    const approvalError = needsSave
      ? `revision ${record.revision} 已保存，但批准失败：${describeError(reason, '批准 Gold record 失败')}`
      : describeError(reason, '批准 Gold record 失败')
    error.value = approvalError
    try {
      await refreshOverviewOnly()
    } catch (refreshReason) {
      error.value = `${approvalError}；同时进度刷新失败：${describeError(refreshReason, '无法刷新 Gold 进度')}`
    }
    busy.value = false
    return
  }
  await refreshAndAdvanceAfterApproval(
    emptyTarget
      ? `revision ${record.revision} 已保存并明确批准为空 Gold。`
      : `revision ${record.revision} 已保存并人工批准。`,
  )
  busy.value = false
}

async function refreshOverviewOnly() {
  if (!selectedGenerationId.value) return
  overview.value = await fetchGoldOverview(selectedGenerationId.value)
}

async function refreshOverviewAfterMutation() {
  try {
    await refreshOverviewOnly()
  } catch (reason) {
    error.value = `操作已成功但进度刷新失败：${describeError(reason, '无法刷新 Gold 进度')}`
  }
}

async function deleteCurrentChunkFromReview() {
  if (!detail.value || isCurrentChunkDeleted.value || busy.value) return
  const reason = lifecycleReason.value.trim()
  const reviewer = reviewerRef.value.trim()
  if (!reviewer) {
    error.value = '移出 chunk 前必须填写本地审核者标识。'
    return
  }
  if (!reason) {
    error.value = '请填写这个 chunk 不合格的具体原因。'
    return
  }
  const dirtySuffix = isDirty.value ? ' 当前未保存的 record 修改将被丢弃。' : ''
  if (
    !window.confirm(
      '确认从当前有效 Gold 审核队列移出该 chunk？这不是物理删除；冻结原文、既有 revision ' +
        '与审计记录仍保留，可在“已移出”列表恢复。移出后有效数量下降，正式 Gold 冻结和 A/B ' +
        `将被阻断。${dirtySuffix}`,
    )
  ) {
    return
  }
  const chunkId = detail.value.chunk.chunk_id
  const lifecycleRevision = detail.value.lifecycle.revision
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    rememberReviewerRef()
    await deleteGoldChunk(
      selectedGenerationId.value,
      chunkId,
      lifecycleRevision,
      reviewer,
      reason,
    )
  } catch (reasonValue) {
    error.value = describeError(reasonValue, '移出 chunk 失败')
    busy.value = false
    return
  }
  clearDetail()
  selectedChunkId.value = ''
  filterState.value = 'all'
  const successNotice =
    '该 chunk 已移出有效审核队列；冻结原文和历史 Gold revision 仍保留，可随时恢复。'
  try {
    await refreshOverviewOnly()
    const nextChunkId =
      overview.value?.next_unapproved_chunk_id ?? overview.value?.chunks[0]?.chunk_id ?? ''
    if (nextChunkId) await selectChunk(nextChunkId, true)
  } catch (reasonValue) {
    error.value = `移出已成功但进度刷新失败：${describeError(reasonValue, '无法刷新 Gold 进度')}`
  }
  notice.value = successNotice
  busy.value = false
}

async function restoreCurrentChunkToReview() {
  if (!detail.value || !isCurrentChunkDeleted.value || busy.value) return
  const reason = lifecycleReason.value.trim()
  const reviewer = reviewerRef.value.trim()
  if (!reviewer) {
    error.value = '恢复 chunk 前必须填写本地审核者标识。'
    return
  }
  if (!reason) {
    error.value = '请填写恢复这个 chunk 的原因。'
    return
  }
  if (
    !window.confirm(
      '确认恢复该 chunk 到当前有效 Gold 审核队列？既有 revision 和批准历史会原样保留，' +
        '它将重新计入有效数量和冻结完成度。',
    )
  ) {
    return
  }
  const chunkId = detail.value.chunk.chunk_id
  const lifecycleRevision = detail.value.lifecycle.revision
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    rememberReviewerRef()
    await restoreGoldChunk(
      selectedGenerationId.value,
      chunkId,
      lifecycleRevision,
      reviewer,
      reason,
    )
  } catch (reasonValue) {
    error.value = describeError(reasonValue, '恢复 chunk 失败')
    busy.value = false
    return
  }
  filterState.value = 'all'
  const successNotice = '该 chunk 已恢复到有效审核队列；历史 Gold revision 和批准记录保持不变。'
  try {
    await refreshOverviewOnly()
    await selectChunk(chunkId, true)
  } catch (reasonValue) {
    error.value = `恢复已成功但进度刷新失败：${describeError(reasonValue, '无法刷新 Gold 进度')}`
  }
  notice.value = successNotice
  busy.value = false
}

async function refreshAndAdvanceAfterApproval(successNotice: string) {
  try {
    await refreshOverviewOnly()
  } catch (reason) {
    notice.value = successNotice
    error.value = `批准已成功但进度刷新失败：${describeError(reason, '无法刷新 Gold 进度')}`
    return
  }
  const nextChunkId = overview.value?.next_unapproved_chunk_id
  if (
    autoAdvanceAfterApproval.value &&
    nextChunkId &&
    nextChunkId !== selectedChunkId.value
  ) {
    if (filterState.value === 'approved') filterState.value = 'all'
    const advanced = await selectChunk(nextChunkId, true)
    notice.value = advanced
      ? `${successNotice} 已进入下一条未批准 chunk。`
      : `${successNotice} 自动进入下一条失败，可从左侧队列继续。`
    return
  }
  notice.value = nextChunkId
    ? successNotice
    : `${successNotice} 当前 generation 已无未批准 chunk。`
}

function handleReviewShortcut(event: KeyboardEvent) {
  if (
    !event.ctrlKey ||
    event.altKey ||
    event.metaKey ||
    event.repeat ||
    event.isComposing ||
    isEditableShortcutTarget(event.target)
  ) {
    return
  }
  if (event.key.toLowerCase() === 's') {
    if (!canSave.value) return
    event.preventDefault()
    void saveRevision()
    return
  }
  if (event.key === 'Enter') {
    if (!canSaveAndApprove.value) return
    event.preventDefault()
    void saveAndApproveCurrentRecord()
  }
}

function isEditableShortcutTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  return (
    target instanceof HTMLInputElement ||
    target instanceof HTMLTextAreaElement ||
    target instanceof HTMLSelectElement ||
    target.isContentEditable
  )
}

onMounted(() => window.addEventListener('keydown', handleReviewShortcut))
onBeforeUnmount(() => window.removeEventListener('keydown', handleReviewShortcut))

async function freezeCurrentGold() {
  if (
    !overview.value?.progress.ready_to_freeze ||
    !reviewerRef.value.trim() ||
    isDirty.value ||
    busy.value
  ) {
    return
  }
  if (
    !window.confirm(
      `确认冻结 ${overview.value.progress.approved}/${overview.value.progress.total} 条已批准 Gold？冻结包不会覆盖旧版本。`,
    )
  ) {
    return
  }
  busy.value = true
  error.value = ''
  notice.value = ''
  let result: Awaited<ReturnType<typeof freezeGoldGeneration>>
  try {
    rememberReviewerRef()
    result = await freezeGoldGeneration(
      selectedGenerationId.value,
      reviewerRef.value.trim(),
    )
  } catch (reason) {
    error.value = describeError(reason, '冻结 Gold generation 失败')
    busy.value = false
    return
  }
  notice.value = `Gold generation 已冻结：${result.gold_generation_id} · ${result.root_sha256}`
  await refreshOverviewAfterMutation()
  busy.value = false
}

async function changeGeneration(event: Event) {
  const select = event.currentTarget as HTMLSelectElement
  const nextGenerationId = select.value
  if (nextGenerationId === selectedGenerationId.value) return
  if (
    !confirmDiscardDirty('当前 Gold record 有未保存修改。确认丢弃修改并切换 generation 吗？')
  ) {
    select.value = selectedGenerationId.value
    return
  }
  selectedGenerationId.value = nextGenerationId
  selectedChunkId.value = ''
  await loadOverview('', true)
}

watch(
  currentGenerations,
  (generations) => {
    if (!generations.some((item) => item.generation_id === selectedGenerationId.value)) {
      const nextGenerationId = generations[0]?.generation_id ?? ''
      if (
        selectedGenerationId.value &&
        !confirmDiscardDirty(
          '当前 Gold record 有未保存修改。current generation 已变化，确认丢弃修改吗？',
        )
      ) {
        return
      }
      selectedGenerationId.value = nextGenerationId
      selectedChunkId.value = ''
      void loadOverview('', true)
    }
  },
  { immediate: true },
)

defineExpose({ flushBeforeClose: () => !busy.value && !loadingChunk.value && !isDirty.value })
</script>

<template>
  <section class="gold-section" aria-label="MF-0 模型选型 Gold 审核">
    <div class="section-heading">
      <div>
        <span class="eyebrow">HUMAN GOLD AUTHORING</span>
        <h2>逐 chunk 建立模型选型 Gold</h2>
      </div>
      <span class="truth-note">完整 record(items=0..N) · 空结果也必须人工批准</span>
    </div>

    <div v-if="!currentGenerations.length" class="gold-empty">
      还没有 current 选型 generation。旧契约 generation 不能进入 Gold 审核或正式 A/B。
    </div>
    <template v-else>
      <div class="gold-toolbar">
        <label>
          current generation
          <select :value="selectedGenerationId" :disabled="busy" @change="changeGeneration">
            <option
              v-for="generation in currentGenerations"
              :key="generation.generation_id"
              :value="generation.generation_id"
            >
              {{ generation.generation_id }} · {{ generation.chunk_count }} chunks
            </option>
          </select>
        </label>
        <label>
          本地审核者标识
          <input v-model="reviewerRef" maxlength="120" @change="rememberReviewerRef" />
        </label>
        <label class="gold-auto-advance">
          审核节奏
          <span>
            <input
              v-model="autoAdvanceAfterApproval"
              type="checkbox"
              @change="rememberAutoAdvancePreference"
            />
            批准后进入下一条未批准
          </span>
        </label>
        <button
          type="button"
          class="gold-secondary"
          :disabled="busy || loadingChunk"
          @click="loadOverview(selectedChunkId)"
        >
          刷新
        </button>
      </div>

      <div v-if="overview" class="gold-progress">
        <div>
          <span>已批准 · 空 {{ overview.progress.empty_approved }} · 原子 {{ overview.progress.approved_items }}</span>
          <strong>{{ overview.progress.approved }}/{{ overview.progress.active_total }}</strong>
        </div>
        <div>
          <span>当前有效 / 原始冻结</span>
          <strong>{{ overview.progress.active_total }}/{{ overview.progress.total }}</strong>
        </div>
        <div><span>已移出（可恢复）</span><strong>{{ overview.progress.deleted }}</strong></div>
        <div><span>草稿</span><strong>{{ overview.progress.draft }}</strong></div>
        <div><span>冻结状态</span><strong>{{ overview.progress.ready_to_freeze ? 'READY' : 'BLOCKED' }}</strong></div>
        <code>{{ overview.selection_root_sha256 }}</code>
      </div>

      <p v-if="error" class="error-banner" role="alert">{{ error }}</p>
      <p v-if="notice" class="gold-notice" role="status">{{ notice }}</p>
      <p v-if="isDirty" class="gold-dirty" role="status">
        当前 record 有未保存修改；可单独保存，或使用“保存、批准并继续”。冻结和安全关闭仍会被阻断。
      </p>
      <p v-if="overview?.progress.deleted" class="gold-deletion-warning" role="status">
        已移出 {{ overview.progress.deleted }} 个不合格 chunk；当前有效
        {{ overview.progress.active_total }}/{{ overview.progress.total }}。冻结原文没有被物理删除，
        但正式 Gold 必须保持完整 {{ overview.progress.total }} 条：请恢复合格条目，或以后发布补齐后的新
        generation；不能把较少条目冒充完整 Gold，也不能进入正式 A/B。
      </p>

      <div v-if="overview" class="gold-workbench">
        <aside class="gold-queue">
          <div class="gold-queue-toolbar">
            <strong>chunk 队列</strong>
            <select v-model="filterState">
              <option value="all">全部</option>
              <option value="unstarted">未开始</option>
              <option value="draft">草稿</option>
              <option value="approved">已批准</option>
              <option value="deleted">已移出（{{ overview.progress.deleted }}）</option>
            </select>
          </div>
          <button
            v-for="chunk in visibleChunks"
            :key="chunk.chunk_id"
            type="button"
            class="gold-queue-item"
            :class="{ 'gold-queue-item--active': chunk.chunk_id === selectedChunkId }"
            :data-state="chunk.state"
            @click="selectChunk(chunk.chunk_id)"
          >
            <span>{{ String(chunk.ordinal + 1).padStart(3, '0') }}</span>
            <div><strong>{{ chunk.work_title }}</strong><small>片段 {{ chunk.work_ordinal + 1 }}</small></div>
            <em>{{ chunk.state }}</em>
          </button>
        </aside>

        <article class="gold-source-pane">
          <header v-if="detail">
            <div><strong>{{ detail.chunk.work_title }}</strong><small>{{ detail.chunk.chunk_id }}</small></div>
            <span>选择右侧条目后，可在下方拖选逐字引文</span>
          </header>
          <div v-if="detail" class="gold-lifecycle-panel" :data-state="detail.lifecycle.state">
            <template v-if="detail.lifecycle.state === 'active'">
              <strong>发现这个 chunk 不合格？</strong>
              <p>可把它移出有效审核队列；冻结原文和全部历史 revision 仍保留，并可在“已移出”列表恢复。</p>
              <label>
                不合格原因
                <textarea
                  v-model="lifecycleReason"
                  rows="2"
                  maxlength="1000"
                  placeholder="例如：包含序言、上下文断裂、切分边界不合理"
                />
              </label>
              <button
                type="button"
                class="gold-danger"
                :disabled="busy || !reviewerRef.trim() || !lifecycleReason.trim()"
                @click="deleteCurrentChunkFromReview"
              >
                移出有效队列（可恢复）
              </button>
            </template>
            <template v-else>
              <strong>该 chunk 已移出有效审核队列</strong>
              <p>
                原因：{{ detail.lifecycle.reason }} · 操作者：{{ detail.lifecycle.reviewer_ref }}。
                冻结原文与历史 Gold revision 仍然保留。
              </p>
              <label>
                恢复原因
                <textarea
                  v-model="lifecycleReason"
                  rows="2"
                  maxlength="1000"
                  placeholder="说明复核后为何恢复"
                />
              </label>
              <button
                type="button"
                class="gold-secondary"
                :disabled="busy || !reviewerRef.trim() || !lifecycleReason.trim()"
                @click="restoreCurrentChunkToReview"
              >
                恢复到有效队列
              </button>
            </template>
          </div>
          <div v-if="loadingChunk" class="gold-pane-empty">正在读取冻结原文…</div>
          <div v-else-if="detail" class="gold-paragraphs">
            <section v-for="paragraph in detail.chunk.paragraphs" :key="paragraph.paragraph_id">
              <div class="gold-paragraph-meta">
                <code>{{ paragraph.paragraph_id }} · [{{ paragraph.start_cp }}, {{ paragraph.end_cp }})</code>
                <button
                  type="button"
                  :disabled="activeItemIndex < 0 || isCurrentChunkDeleted"
                  @click="useWholeParagraph(activeItemIndex, paragraph)"
                >
                  整段引用
                </button>
              </div>
              <div
                class="gold-paragraph-text"
                title="拖选文字后自动写入当前 Gold 条目的逐字引文"
                @mouseup="captureParagraphSelection(paragraph, $event)"
              >{{ paragraph.text }}</div>
            </section>
          </div>
          <div v-else class="gold-pane-empty">请选择一个 chunk。</div>
        </article>

        <article class="gold-record-pane">
          <header>
            <div>
              <strong>完整 Gold record</strong>
              <small>
                当前 revision {{ detail?.current_record?.revision ?? 0 }} ·
                {{ detail?.current_record?.state ?? 'unstarted' }}
              </small>
            </div>
            <button
              type="button"
              class="gold-secondary"
              :disabled="!detail || busy || isCurrentChunkDeleted"
              @click="addItem"
            >
              添加原子
            </button>
          </header>

          <div v-if="!detail" class="gold-pane-empty">等待 chunk 原文。</div>
          <div v-else-if="!items.length" class="gold-empty-record">
            <strong>当前完整 target 将是 items=[]</strong>
            <p>只有通读本 chunk 并独立批准后，它才会成为空 Gold；缺少 record 不会被当作空结果。</p>
          </div>
          <div v-else class="gold-items">
            <fieldset
              v-for="(item, itemIndex) in items"
              :key="itemIndex"
              :disabled="isCurrentChunkDeleted"
              :class="{ 'gold-item--active': itemIndex === activeItemIndex }"
              @focusin="activeItemIndex = itemIndex"
              @click="activeItemIndex = itemIndex"
            >
              <legend>原子 {{ itemIndex + 1 }}</legend>
              <button type="button" class="gold-remove" @click="removeItem(itemIndex)">删除</button>
              <div class="gold-form-grid">
                <label>类型<select v-model="item.atom_kind" @change="onAtomKindChanged(item)"><option v-for="kind in atomKinds" :key="kind.value" :value="kind.value">{{ kind.label }}</option></select></label>
                <label>重要性<select v-model="item.importance"><option value="critical">critical</option><option value="normal">normal</option></select></label>
                <label class="gold-wide">标题<input v-model="item.title" maxlength="240" /></label>
                <label class="gold-wide">最小观察<textarea v-model="item.observation" rows="2" /></label>
                <label class="gold-wide">解释<textarea v-model="item.interpretation" rows="2" /></label>
                <label>适用范围<textarea v-model="item.applicability" rows="2" /></label>
                <label>局限<textarea v-model="item.limitations" rows="2" /></label>
                <label class="gold-wide">逐字引文<textarea v-model="item.model_quote" rows="4" spellcheck="false" /></label>
                <label class="gold-wide">paragraph ID<input v-model="item.paragraph_id" readonly /></label>
                <label>段内 code-point 起点<input v-model.number="item.paragraph_offset_start" type="number" min="0" /></label>
                <label>重要性理由<input v-model="item.importance_reason" /></label>
                <label>观察可信度<select v-model="item.observation_confidence"><option value="confirmed">confirmed</option><option value="uncertain">uncertain</option><option value="conflict">conflict</option></select></label>
                <label>解释可信度<select v-model="item.interpretation_confidence"><option value="inferred">inferred</option><option value="uncertain">uncertain</option><option value="conflict">conflict</option></select></label>
              </div>
              <div class="gold-subjects">
                <div class="gold-subject-heading"><strong>人物主体</strong><button type="button" @click="addSubject(itemIndex)">添加</button></div>
                <div v-for="(subject, subjectIndex) in item.subject_mentions" :key="subjectIndex">
                  <input v-model="subject.name" placeholder="原文人物称呼" />
                  <select v-model="subject.role"><option v-for="role in subjectRoles" :key="role.value" :value="role.value">{{ role.label }}</option></select>
                  <button type="button" @click="item.subject_mentions.splice(subjectIndex, 1)">移除</button>
                </div>
              </div>
            </fieldset>
          </div>

          <div v-if="detail && !isCurrentChunkDeleted" class="gold-record-actions">
            <button type="button" class="gold-primary" :disabled="!canSave" @click="saveRevision">
              {{ busy ? '正在保存…' : items.length ? '保存为新 revision' : '保存空 record revision' }}
            </button>
            <label
              v-if="items.length === 0 && detail.current_record?.state !== 'approved'"
              class="gold-empty-confirm"
            >
              <input v-model="emptyApprovalConfirmed" type="checkbox" />
              我已逐段阅读，确认这个 chunk 没有任何应标注原子；允许保存并批准空结果。
            </label>
            <button
              v-if="detail.current_record?.state !== 'approved'"
              type="button"
              class="gold-approve"
              :disabled="!canSaveAndApprove"
              @click="saveAndApproveCurrentRecord"
            >
              {{ detail.current_record?.state === 'draft' && !isDirty ? '批准并继续' : '保存、批准并继续' }}
            </button>
            <span v-else-if="detail.current_record?.state === 'approved'" class="gold-approved">
              已由 {{ detail.current_record.reviewer_ref }} 批准
            </span>
            <small class="gold-shortcuts">焦点离开输入框后：Ctrl+S 保存 revision · Ctrl+Enter 保存并批准</small>
          </div>
          <div v-else-if="detail" class="gold-record-actions gold-record-actions--deleted">
            <strong>只读历史</strong>
            <span>该 chunk 已移出，不能保存、批准或冻结；恢复后既有 revision 会重新可用。</span>
          </div>
        </article>
      </div>

      <div v-if="overview" class="gold-freeze-row">
        <div>
          <strong>冻结不可变 Gold generation</strong>
          <span v-if="overview.frozen_generations.length">
            已有 {{ overview.frozen_generations.length }} 个历史冻结版本；新版本不会覆盖旧版本。
          </span>
          <span v-else-if="overview.progress.deleted">
            已移出 chunk 时禁止冻结；必须恢复或以后用补齐后的新 generation，不能以
            {{ overview.progress.active_total }} 条代替 {{ overview.progress.total }} 条。
          </span>
          <span v-else>只有全部 {{ overview.progress.total }}/{{ overview.progress.total }} 条人工批准后才可冻结。</span>
        </div>
        <button
          type="button"
          class="gold-primary"
          :disabled="!overview.progress.ready_to_freeze || !reviewerRef.trim() || isDirty || busy"
          @click="freezeCurrentGold"
        >
          冻结 Gold
        </button>
      </div>
    </template>
  </section>
</template>

<style scoped>
.gold-section { margin-top: 2.5rem; }
.gold-empty, .gold-pane-empty { padding: 1.5rem; border: 1px solid #c8cec8; color: #75817d; background: #f7f6f1; }
.gold-toolbar { padding: 1rem; border: 1px solid #c8cec8; background: #f7f6f1; display: grid; grid-template-columns: minmax(18rem, 1fr) minmax(12rem, .45fr) minmax(13rem, .5fr) auto; gap: .8rem; align-items: end; }
.gold-toolbar label, .gold-form-grid label { display: grid; gap: .35rem; color: #65736e; font-size: .75rem; }
.gold-auto-advance span { min-height: 2.35rem; display: flex; align-items: center; gap: .5rem; }
.gold-auto-advance input { width: auto; min-height: 0; }
.gold-toolbar input, .gold-toolbar select, .gold-form-grid input, .gold-form-grid select, .gold-form-grid textarea, .gold-queue-toolbar select, .gold-subjects input, .gold-subjects select { width: 100%; min-height: 2.35rem; padding: .55rem .65rem; border: 1px solid #adb8b2; color: #203a33; background: #fff; font: inherit; }
.gold-progress { border: 1px solid #c8cec8; border-top: 0; display: grid; grid-template-columns: repeat(5, minmax(7rem, .25fr)) minmax(16rem, 1fr); background: #edf0eb; }
.gold-progress > div { padding: .75rem 1rem; border-right: 1px solid #cfd5d0; display: grid; gap: .2rem; }
.gold-progress span { color: #74807c; font-size: .7rem; }
.gold-progress strong { color: #1c4f43; }
.gold-progress code { padding: 1rem; align-self: center; color: #53645f; font-size: .68rem; overflow-wrap: anywhere; }
.gold-notice { margin: 1rem 0 0; padding: .85rem 1rem; border-left: .25rem solid #3f9d83; color: #285f51; background: #e4f1ec; overflow-wrap: anywhere; }
.gold-dirty { margin: 1rem 0 0; padding: .85rem 1rem; border-left: .25rem solid #d59b55; color: #6c5234; background: #f4eadb; overflow-wrap: anywhere; }
.gold-deletion-warning { margin: 1rem 0 0; padding: .85rem 1rem; border-left: .25rem solid #b75347; color: #6f352e; background: #f7e5e1; line-height: 1.6; overflow-wrap: anywhere; }
.gold-workbench { margin-top: 1rem; min-height: 44rem; display: grid; grid-template-columns: 14rem minmax(20rem, .9fr) minmax(25rem, 1.1fr); border: 1px solid #bec6c0; background: #f7f6f1; }
.gold-queue { min-width: 0; max-height: 58rem; border-right: 1px solid #cbd1cc; overflow-y: auto; }
.gold-queue-toolbar { position: sticky; top: 0; z-index: 2; padding: .8rem; border-bottom: 1px solid #cbd1cc; background: #e9ece7; display: grid; gap: .55rem; }
.gold-queue-item { width: 100%; padding: .7rem .65rem; border: 0; border-bottom: 1px solid #d9ddd8; color: #324a44; background: transparent; display: grid; grid-template-columns: 2.2rem minmax(0, 1fr); gap: .2rem .5rem; text-align: left; cursor: pointer; }
.gold-queue-item:hover, .gold-queue-item--active { background: #e5efeb; }
.gold-queue-item > span { grid-row: 1 / 3; color: #0f766e; font: .68rem Consolas, monospace; }
.gold-queue-item div { min-width: 0; display: grid; gap: .15rem; }
.gold-queue-item strong, .gold-queue-item small { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.gold-queue-item small { color: #7a8581; }
.gold-queue-item em { color: #89714e; font: normal .65rem Consolas, monospace; }
.gold-queue-item[data-state='approved'] em { color: #0f766e; }
.gold-queue-item[data-state='deleted'] { background: #f5e7e3; }
.gold-queue-item[data-state='deleted'] em { color: #9a453a; }
.gold-source-pane, .gold-record-pane { min-width: 0; max-height: 58rem; overflow-y: auto; }
.gold-source-pane { border-right: 1px solid #cbd1cc; }
.gold-source-pane > header, .gold-record-pane > header { position: sticky; top: 0; z-index: 2; min-height: 4.5rem; padding: .85rem 1rem; border-bottom: 1px solid #cbd1cc; background: #e9ece7; display: flex; justify-content: space-between; align-items: center; gap: 1rem; }
.gold-source-pane header div, .gold-record-pane header div { display: grid; gap: .25rem; min-width: 0; }
.gold-source-pane header small, .gold-record-pane header small { color: #76817d; overflow-wrap: anywhere; }
.gold-source-pane header > span { color: #6d7974; font-size: .72rem; text-align: right; }
.gold-lifecycle-panel { padding: .85rem 1rem; border-bottom: 1px solid #d8c7bf; background: #f8eee9; display: grid; gap: .55rem; }
.gold-lifecycle-panel[data-state='deleted'] { background: #f5e2de; }
.gold-lifecycle-panel p { margin: 0; color: #6b5b54; font-size: .75rem; line-height: 1.55; }
.gold-lifecycle-panel label { display: grid; gap: .35rem; color: #765b50; font-size: .72rem; }
.gold-lifecycle-panel textarea { width: 100%; padding: .55rem .65rem; border: 1px solid #bda99f; background: #fff; font: inherit; resize: vertical; }
.gold-paragraphs section { padding: 1rem; border-bottom: 1px solid #d8ddd8; }
.gold-paragraph-meta { margin-bottom: .6rem; display: flex; justify-content: space-between; gap: .5rem; align-items: center; }
.gold-paragraph-meta code { color: #72817b; font-size: .62rem; overflow-wrap: anywhere; }
.gold-paragraph-meta button, .gold-subjects button { border: 0; color: #0f6f67; background: transparent; cursor: pointer; }
.gold-paragraph-text { padding: .75rem; border-left: .2rem solid #87aaa1; color: #263c36; background: #fff; font-family: Georgia, 'Songti SC', serif; line-height: 1.85; white-space: pre-wrap; user-select: text; cursor: text; }
.gold-empty-record { margin: 1rem; padding: 1rem; border-left: .3rem solid #d59b55; background: #f4eadb; }
.gold-empty-record p { margin: .5rem 0 0; color: #6c6254; font-size: .8rem; line-height: 1.6; }
.gold-items { padding: 1rem; display: grid; gap: 1rem; }
.gold-items fieldset { position: relative; margin: 0; padding: 1rem; border: 1px solid #bdc7c1; }
.gold-items fieldset.gold-item--active { border-color: #0f766e; box-shadow: 0 0 0 2px rgba(15,118,110,.08); }
.gold-items legend { padding: 0 .4rem; color: #0f766e; font-weight: 700; }
.gold-remove { position: absolute; top: .6rem; right: .65rem; border: 0; color: #934a3c; background: transparent; cursor: pointer; }
.gold-form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .7rem; }
.gold-form-grid .gold-wide { grid-column: 1 / -1; }
.gold-form-grid textarea { resize: vertical; line-height: 1.5; }
.gold-subjects { margin-top: .8rem; padding-top: .8rem; border-top: 1px solid #d4d9d5; display: grid; gap: .5rem; }
.gold-subject-heading, .gold-subjects > div { display: grid; grid-template-columns: minmax(0, 1fr) 8rem auto; gap: .5rem; align-items: center; }
.gold-subject-heading strong { grid-column: 1 / 3; }
.gold-record-actions { position: sticky; bottom: 0; padding: 1rem; border-top: 1px solid #c6cdc8; background: #eef0eb; display: grid; gap: .65rem; }
.gold-primary, .gold-approve, .gold-secondary, .gold-danger { min-height: 2.65rem; padding: 0 1rem; border: 1px solid #0f766e; cursor: pointer; }
.gold-primary { color: #fff; background: #0f766e; }
.gold-approve { color: #173f35; background: #d6eee7; }
.gold-secondary { color: #27443c; background: transparent; }
.gold-danger { color: #fff; border-color: #a64d42; background: #a64d42; }
.gold-record-actions--deleted { color: #764b43; background: #f5e2de; }
.gold-primary:disabled, .gold-approve:disabled, .gold-secondary:disabled, .gold-danger:disabled { opacity: .5; cursor: not-allowed; }
.gold-empty-confirm { padding: .75rem; color: #625848; background: #f4eadb; display: flex; gap: .6rem; align-items: flex-start; font-size: .8rem; }
.gold-approved { padding: .75rem; color: #1f604f; background: #e4f1ec; }
.gold-shortcuts { color: #76817d; font-size: .7rem; }
.gold-freeze-row { margin-top: 1rem; padding: 1rem 1.25rem; border: 1px solid #c8cec8; background: #f7f6f1; display: flex; justify-content: space-between; align-items: center; gap: 1rem; }
.gold-freeze-row div { display: grid; gap: .3rem; }
.gold-freeze-row span { color: #74807c; font-size: .78rem; }
@media (max-width: 1280px) {
  .gold-workbench { grid-template-columns: 12rem minmax(18rem, .8fr) minmax(23rem, 1.2fr); }
}
@media (max-width: 980px) {
  .gold-toolbar, .gold-progress, .gold-workbench { grid-template-columns: 1fr; }
  .gold-workbench { max-height: none; }
  .gold-queue, .gold-source-pane { max-height: 28rem; border-right: 0; border-bottom: 1px solid #cbd1cc; }
  .gold-record-pane { max-height: none; }
  .gold-freeze-row { align-items: stretch; flex-direction: column; }
}
</style>
