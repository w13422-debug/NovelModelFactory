import { computed, reactive, ref } from 'vue'

import type { Mf1EvidenceAnchor } from '@/api/candidates'
import {
  createPartitionPlan,
  fetchPartitionPlan,
  fetchPartitionPlans,
  freezePartitionPlan,
  savePartitionAssignments,
  type Mf1PartitionAssignment,
  type Mf1PartitionPlan,
} from '@/api/partitions'
import {
  createProject,
  fetchProjectSources,
  fetchProjects,
  type Mf1Project,
  type Mf1SourceWork,
} from '@/api/projects'
import {
  commitSourceImport,
  createSourcePreflight,
  decideSourceIssue,
  discardSourceImport,
  fetchParagraphCandidateLinks,
  fetchSourceImportTree,
  fetchSourceParagraph,
  fetchSourceTree,
  updateSourceNode,
  type Mf1IssueDecision,
  type Mf1ParagraphCandidateLink,
  type Mf1SourceImport,
  type Mf1SourceNodeUpdate,
  type Mf1SourceParagraph,
  type Mf1SourceTree,
} from '@/api/sources'

export interface Mf1SourceDraft {
  path: string
  title: string
  author: string
  source_format: 'txt' | 'epub'
}

function newSourceDraft(): Mf1SourceDraft {
  return { path: '', title: '', author: '', source_format: 'txt' }
}

function sourceSignature(value: Mf1SourceDraft): string {
  return JSON.stringify(value)
}

function assignmentsSignature(value: Mf1PartitionAssignment[]): string {
  return JSON.stringify(
    value.map(({ work_id, partition, reason }) => ({ work_id, partition, reason })).sort((a, b) =>
      a.work_id.localeCompare(b.work_id),
    ),
  )
}

export function formatMf1Error(error: unknown, fallback: string): string {
  if (error instanceof Error) {
    const maybeApi = error as Error & { code?: string; requestId?: string | null; details?: unknown }
    const code = maybeApi.code ? `（${maybeApi.code}` : ''
    const requestId = maybeApi.requestId ? `${code ? ' · ' : '（'}request_id: ${maybeApi.requestId}` : ''
    const suffix = code || requestId ? `${code}${requestId}）` : ''
    const details = formatMf1Details(maybeApi.details)
    return `${error.message}${suffix}${details ? ` · ${details}` : ''}`
  }
  return fallback
}

function formatMf1Details(details: unknown): string {
  if (!details || typeof details !== 'object') return ''
  const issues = (details as { issues?: unknown }).issues
  if (Array.isArray(issues)) {
    return issues
      .map((issue) => {
        if (!issue || typeof issue !== 'object') return ''
        const item = issue as { location?: unknown; message?: unknown }
        const location = Array.isArray(item.location) ? item.location.join('.') : ''
        return [location, typeof item.message === 'string' ? item.message : ''].filter(Boolean).join('：')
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

export function createMf1SourceWorkspace() {
  const projects = ref<Mf1Project[]>([])
  const works = ref<Mf1SourceWork[]>([])
  const selectedProjectId = ref('')
  const selectedDocumentId = ref('')
  const sourceDraft = reactive<Mf1SourceDraft>(newSourceDraft())
  const sourceImport = ref<Mf1SourceImport | null>(null)
  const sourceTree = ref<Mf1SourceTree | null>(null)
  const sourceParagraphs = ref<Mf1SourceParagraph[]>([])
  const evidenceParagraph = ref<Mf1SourceParagraph | null>(null)
  const evidenceParagraphId = ref('')
  const evidenceHighlight = ref<Mf1EvidenceAnchor | null>(null)
  const paragraphCandidateLinks = ref<Mf1ParagraphCandidateLink[]>([])
  const includeCandidateHistory = ref(false)
  const activeView = ref<'source' | 'candidates' | 'teachers'>('source')
  const sourceRequestKey = ref('')
  const sourceBaseline = ref(sourceSignature(sourceDraft))
  const plans = ref<Mf1PartitionPlan[]>([])
  const partitionPlan = ref<Mf1PartitionPlan | null>(null)
  const partitionAssignments = ref<Mf1PartitionAssignment[]>([])
  const partitionBaseline = ref(assignmentsSignature([]))
  const busy = ref(false)
  const error = ref('')
  const notice = ref('')

  const selectedProject = computed(
    () => projects.value.find((project) => project.id === selectedProjectId.value) ?? null,
  )
  const sourceFormDirty = computed(() => sourceSignature(sourceDraft) !== sourceBaseline.value)
  const hasOpenSourceSession = computed(
    () => sourceImport.value?.state === 'preflight',
  )
  const hasOpenBlockingIssue = computed(() =>
    (sourceImport.value?.issues ?? sourceTree.value?.issues ?? []).some(
      (issue) => issue.severity === 'block' && (issue.decision ?? 'open') === 'open',
    ),
  )
  const canCommitPreflight = computed(
    () =>
      sourceImport.value?.state === 'preflight' &&
      Number.isInteger(sourceImport.value.revision) &&
      (sourceImport.value.revision ?? 0) >= 1 &&
      !hasOpenBlockingIssue.value &&
      !busy.value,
  )
  const partitionDirty = computed(
    () => assignmentsSignature(partitionAssignments.value) !== partitionBaseline.value,
  )
  const dirty = computed(
    () => sourceFormDirty.value || hasOpenSourceSession.value || partitionDirty.value,
  )

  function clearError() {
    error.value = ''
  }

  function resetSourceDraft() {
    Object.assign(sourceDraft, newSourceDraft())
    sourceBaseline.value = sourceSignature(sourceDraft)
    sourceRequestKey.value = ''
    sourceImport.value = null
    sourceTree.value = null
  }

  function setSourceDraft(next: Partial<Mf1SourceDraft>) {
    Object.assign(sourceDraft, next)
  }

  function startNewSourceDraft() {
    resetSourceDraft()
  }

  function requestKey(): string {
    if (!sourceRequestKey.value) sourceRequestKey.value = crypto.randomUUID()
    return sourceRequestKey.value
  }

  async function refreshProjects(selectFirst = true) {
    busy.value = true
    clearError()
    try {
      projects.value = await fetchProjects()
      if (selectedProjectId.value && !projects.value.some((item) => item.id === selectedProjectId.value)) {
        selectedProjectId.value = ''
      }
      if (selectFirst && !selectedProjectId.value && projects.value[0]) {
        await selectProject(projects.value[0].id, true)
      }
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法读取项目列表')
    } finally {
      busy.value = false
    }
  }

  async function createNewProject(name: string): Promise<Mf1Project | null> {
    busy.value = true
    clearError()
    try {
      const project = await createProject(name.trim())
      projects.value = [project, ...projects.value.filter((item) => item.id !== project.id)]
      await selectProject(project.id, true)
      notice.value = `已创建项目「${project.name}」`
      return project
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法创建项目')
      return null
    } finally {
      busy.value = false
    }
  }

  async function selectProject(projectId: string, force = false): Promise<boolean> {
    if (!force && (busy.value || dirty.value)) return false
    selectedProjectId.value = projectId
    selectedDocumentId.value = ''
    sourceParagraphs.value = []
    evidenceParagraph.value = null
    evidenceHighlight.value = null
    paragraphCandidateLinks.value = []
    activeView.value = 'source'
    resetSourceDraft()
    partitionPlan.value = null
    partitionAssignments.value = []
    partitionBaseline.value = assignmentsSignature([])
    await refreshProjectData()
    return !error.value
  }

  async function refreshProjectData() {
    if (!selectedProjectId.value) return
    busy.value = true
    clearError()
    try {
      const [loadedWorks, loadedPlans] = await Promise.all([
        fetchProjectSources(selectedProjectId.value),
        fetchPartitionPlans(selectedProjectId.value),
      ])
      works.value = loadedWorks
      plans.value = loadedPlans
      if (partitionPlan.value && !loadedPlans.some((plan) => plan.id === partitionPlan.value?.id)) {
        partitionPlan.value = null
      }
      if (!partitionPlan.value && loadedPlans[0]) await loadPartitionPlan(loadedPlans[0].id)
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法读取项目来源或分区计划')
    } finally {
      busy.value = false
    }
  }

  async function preflightSource(): Promise<boolean> {
    if (!selectedProjectId.value || !sourceDraft.path.trim()) {
      error.value = '请先选择一个项目和 TXT / EPUB 本地文件。'
      return false
    }
    busy.value = true
    clearError()
    notice.value = ''
    try {
      const result = await createSourcePreflight(selectedProjectId.value, {
        path: sourceDraft.path,
        title: sourceDraft.title,
        author: sourceDraft.author,
        source_format: sourceDraft.source_format,
        request_key: requestKey(),
      })
      sourceImport.value = result
      sourceBaseline.value = sourceSignature(sourceDraft)
      sourceTree.value = await fetchSourceImportTree(result.id)
      notice.value = '预检已完成。请处理结构节点和问题后再提交来源。'
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '来源预检失败')
      return false
    } finally {
      busy.value = false
    }
  }

  async function refreshPreflightTree() {
    if (!sourceImport.value) return
    busy.value = true
    clearError()
    try {
      sourceTree.value = await fetchSourceImportTree(sourceImport.value.id)
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法刷新预检树')
    } finally {
      busy.value = false
    }
  }

  async function saveNode(
    nodeId: string,
    editable: Mf1SourceNodeUpdate,
    expectedRevision: number,
  ): Promise<boolean> {
    busy.value = true
    clearError()
    try {
      if (!sourceImport.value) return false
      const saved = await updateSourceNode(sourceImport.value.id, nodeId, expectedRevision, editable)
      sourceImport.value = saved
      sourceTree.value = { nodes: saved.nodes ?? [], issues: saved.issues ?? [], revision: saved.revision }
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法保存结构节点')
      return false
    } finally {
      busy.value = false
    }
  }

  async function decideIssue(
    issueId: string,
    decision: Exclude<Mf1IssueDecision, 'open'>,
    expectedRevision: number,
  ): Promise<boolean> {
    busy.value = true
    clearError()
    try {
      if (!sourceImport.value) return false
      const saved = await decideSourceIssue(sourceImport.value.id, issueId, expectedRevision, decision)
      sourceImport.value = saved
      sourceTree.value = { nodes: saved.nodes ?? [], issues: saved.issues ?? [], revision: saved.revision }
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法保存问题决策')
      return false
    } finally {
      busy.value = false
    }
  }

  async function commitPreflight(): Promise<boolean> {
    if (!sourceImport.value || !canCommitPreflight.value) return false
    busy.value = true
    clearError()
    try {
      const committed = await commitSourceImport(sourceImport.value.id, sourceImport.value.revision ?? 0)
      sourceImport.value = committed
      const documentId = committed.committed_document_id ?? committed.document_id
      resetSourceDraft()
      await refreshProjectData()
      if (documentId) await loadSourceEvidence(documentId)
      notice.value = '来源已提交并写入项目。'
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '提交来源失败')
      return false
    } finally {
      busy.value = false
    }
  }

  async function discardPreflight(): Promise<boolean> {
    if (!sourceImport.value) {
      resetSourceDraft()
      return true
    }
    busy.value = true
    clearError()
    try {
      await discardSourceImport(sourceImport.value.id, sourceImport.value.revision ?? 0)
      resetSourceDraft()
      notice.value = '已丢弃未提交的来源预检。'
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '丢弃预检失败')
      return false
    } finally {
      busy.value = false
    }
  }

  async function loadSourceEvidence(documentId: string): Promise<boolean> {
    busy.value = true
    clearError()
    try {
      const tree = await fetchSourceTree(documentId)
      selectedDocumentId.value = documentId
      sourceTree.value = tree
      sourceParagraphs.value = tree.paragraphs ?? []
      evidenceParagraph.value = sourceParagraphs.value[0] ?? null
      evidenceHighlight.value = null
      paragraphCandidateLinks.value = evidenceParagraph.value
        ? await fetchParagraphCandidateLinks(evidenceParagraph.value.id, includeCandidateHistory.value)
        : []
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法读取正式来源树和段落证据')
      return false
    } finally {
      busy.value = false
    }
  }

  async function loadParagraphEvidence(paragraphId = evidenceParagraphId.value): Promise<boolean> {
    const cleanId = paragraphId.trim()
    if (!cleanId) {
      error.value = '请输入正式来源段落 ID。'
      return false
    }
    busy.value = true
    clearError()
    try {
      evidenceParagraphId.value = cleanId
      const [paragraph, links] = await Promise.all([
        fetchSourceParagraph(cleanId),
        fetchParagraphCandidateLinks(cleanId, includeCandidateHistory.value),
      ])
      evidenceParagraph.value = paragraph
      paragraphCandidateLinks.value = links
      selectedDocumentId.value = paragraph.document_id
      if (evidenceHighlight.value?.paragraph_id !== paragraph.id) evidenceHighlight.value = null
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法读取正式来源段落证据')
      return false
    } finally {
      busy.value = false
    }
  }

  async function setCandidateHistory(includeHistory: boolean): Promise<boolean> {
    includeCandidateHistory.value = includeHistory
    if (!evidenceParagraph.value) {
      paragraphCandidateLinks.value = []
      return true
    }
    busy.value = true
    clearError()
    try {
      paragraphCandidateLinks.value = await fetchParagraphCandidateLinks(
        evidenceParagraph.value.id,
        includeHistory,
      )
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法读取段落关联候选')
      return false
    } finally {
      busy.value = false
    }
  }

  async function openEvidence(anchor: Mf1EvidenceAnchor): Promise<boolean> {
    if (!selectedProjectId.value) return false
    const hasDocumentContext =
      selectedDocumentId.value === anchor.document_id &&
      sourceParagraphs.value.some((paragraph) => paragraph.id === anchor.paragraph_id)
    if (!hasDocumentContext && !(await loadSourceEvidence(anchor.document_id))) return false
    if (!(await loadParagraphEvidence(anchor.paragraph_id))) return false
    const paragraph = evidenceParagraph.value
    if (
      !paragraph || paragraph.document_id !== anchor.document_id ||
      anchor.char_start < paragraph.char_start || anchor.char_end > paragraph.char_end ||
      anchor.char_end <= anchor.char_start
    ) {
      error.value = '候选证据坐标与正式来源段落不一致。'
      return false
    }
    const localStart = anchor.char_start - paragraph.char_start
    const localEnd = anchor.char_end - paragraph.char_start
    const sourceQuote = Array.from(paragraph.text).slice(localStart, localEnd).join('')
    if (sourceQuote !== anchor.source_quote) {
      error.value = '候选证据文字与正式来源切片不一致。'
      return false
    }
    evidenceHighlight.value = anchor
    activeView.value = 'source'
    notice.value = `已回查候选证据：${anchor.paragraph_id}`
    return true
  }

  async function loadPartitionPlan(planId: string): Promise<boolean> {
    busy.value = true
    clearError()
    try {
      const loaded = await fetchPartitionPlan(planId)
      partitionPlan.value = loaded
      partitionAssignments.value = loaded.assignments.map((assignment) => ({ ...assignment }))
      partitionBaseline.value = assignmentsSignature(partitionAssignments.value)
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法读取作品分区计划')
      return false
    } finally {
      busy.value = false
    }
  }

  async function createNewPartitionPlan(): Promise<boolean> {
    if (!selectedProjectId.value) return false
    busy.value = true
    clearError()
    try {
      const created = await createPartitionPlan(selectedProjectId.value)
      plans.value = [created, ...plans.value.filter((plan) => plan.id !== created.id)]
      partitionPlan.value = created
      partitionAssignments.value = []
      partitionBaseline.value = assignmentsSignature([])
      notice.value = `已创建分区草案 #${created.generation_no}`
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '无法创建分区计划')
      return false
    } finally {
      busy.value = false
    }
  }

  function seedPartitionAssignments() {
    if (!partitionPlan.value || partitionPlan.value.state !== 'draft') return
    partitionAssignments.value = works.value.map((work) => ({
      work_id: work.id,
      partition: 'train',
      reason: '',
      title: work.title,
      author: work.author,
      identity_key: work.identity_key,
    }))
  }

  function setPartitionAssignment(workId: string, patch: Partial<Mf1PartitionAssignment>) {
    partitionAssignments.value = partitionAssignments.value.map((assignment) =>
      assignment.work_id === workId ? { ...assignment, ...patch } : assignment,
    )
  }

  async function saveAssignments(): Promise<boolean> {
    if (!partitionPlan.value || partitionPlan.value.state !== 'draft') return false
    busy.value = true
    clearError()
    try {
      const saved = await savePartitionAssignments(
        partitionPlan.value.id,
        partitionPlan.value.revision,
        partitionAssignments.value,
      )
      partitionPlan.value = saved
      partitionAssignments.value = saved.assignments.map((assignment) => ({ ...assignment }))
      partitionBaseline.value = assignmentsSignature(partitionAssignments.value)
      plans.value = plans.value.map((plan) => plan.id === saved.id ? saved : plan)
      notice.value = `分区草案 revision ${saved.revision} 已保存。`
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '保存作品分区失败')
      return false
    } finally {
      busy.value = false
    }
  }

  async function freezePlan(): Promise<boolean> {
    if (!partitionPlan.value || partitionPlan.value.state !== 'draft' || partitionDirty.value) return false
    busy.value = true
    clearError()
    try {
      const frozen = await freezePartitionPlan(partitionPlan.value.id, partitionPlan.value.revision)
      partitionPlan.value = frozen
      partitionAssignments.value = frozen.assignments.map((assignment) => ({ ...assignment }))
      partitionBaseline.value = assignmentsSignature(partitionAssignments.value)
      plans.value = plans.value.map((plan) => plan.id === frozen.id ? frozen : plan)
      notice.value = `分区计划已冻结：${frozen.root_sha256 ?? frozen.id}`
      return true
    } catch (reason) {
      error.value = formatMf1Error(reason, '冻结作品分区失败')
      return false
    } finally {
      busy.value = false
    }
  }

  return {
    projects, works, selectedProjectId, selectedProject, selectedDocumentId,
    sourceDraft, sourceImport, sourceTree, sourceParagraphs, evidenceParagraph, evidenceParagraphId,
    evidenceHighlight, paragraphCandidateLinks, includeCandidateHistory, activeView, sourceRequestKey,
    plans, partitionPlan, partitionAssignments, busy, error, notice,
    sourceFormDirty, hasOpenSourceSession, hasOpenBlockingIssue, canCommitPreflight, partitionDirty, dirty,
    clearError, setSourceDraft, startNewSourceDraft, resetSourceDraft,
    refreshProjects, createNewProject, selectProject, refreshProjectData,
    preflightSource, refreshPreflightTree, saveNode, decideIssue, commitPreflight, discardPreflight,
    loadSourceEvidence, loadParagraphEvidence, setCandidateHistory, openEvidence,
    loadPartitionPlan, createNewPartitionPlan,
    seedPartitionAssignments, setPartitionAssignment, saveAssignments, freezePlan,
  }
}

export type Mf1SourceWorkspace = ReturnType<typeof createMf1SourceWorkspace>
