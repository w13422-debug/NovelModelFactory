import { defineComponent } from 'vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as candidateApi from '@/api/candidates'
import type {
  Mf1CandidateAttempt,
  Mf1CandidateDetail,
  Mf1CandidateSummary,
  Mf1EvidenceAnchor,
} from '@/api/candidates'
import type { Mf1SourceWork } from '@/api/projects'
import type { Mf1SourceTree } from '@/api/sources'
import Mf1CandidatePanel from './Mf1CandidatePanel.vue'

vi.mock('@/api/candidates')
enableAutoUnmount(afterEach)

const anchor: Mf1EvidenceAnchor = {
  document_id: 'doc-1',
  paragraph_id: 'paragraph-1',
  char_start: 8,
  char_end: 13,
  source_quote: '他答应了。',
  binding_ordinal: 4,
  method: 'exact',
}

const secondAnchor: Mf1EvidenceAnchor = {
  ...anchor,
  paragraph_id: 'paragraph-2',
  char_start: 21,
  char_end: 26,
  binding_ordinal: 7,
}

const payload = {
  atom_kind: 'decision' as const,
  title: '作出选择',
  observation: '人物明确答应。',
  interpretation: '',
  applicability: '',
  limitations: '',
  model_quote: '他答应了。',
  paragraph_id_hint: 'paragraph-1',
  subject_mentions: [],
  observation_confidence: 'confirmed' as const,
  interpretation_confidence: 'inferred' as const,
}

const summary: Mf1CandidateSummary = {
  id: 'candidate-1',
  attempt_id: 'attempt-1',
  project_id: 'project-1',
  document_id: 'doc-1',
  chunk_id: 'chunk-1',
  root_id: 'candidate-1',
  parent_revision_id: null,
  revision_no: 3,
  ordinal: 1,
  binding_status: 'exact_ambiguous',
  review_state: 'pending',
  review_revision: 5,
  title: payload.title,
  atom_kind: payload.atom_kind,
}

const attempt: Mf1CandidateAttempt = {
  id: 'attempt-1',
  project_id: 'project-1',
  document_id: 'doc-1',
  chunk_id: 'chunk-1',
  origin: 'manual',
  model_ref: '',
  state: 'bound',
  raw_response: '{"schema":"book-atom-candidate/v1","items":[{"title":"作出选择"}]}',
  parsed_response: { schema: 'book-atom-candidate/v1', items: [payload] },
  parse_error_code: null,
  parse_error: null,
}

function makeDetail(overrides: Partial<Mf1CandidateDetail> = {}): Mf1CandidateDetail {
  return {
    ...summary,
    payload,
    attempt,
    bindings: [anchor, secondAnchor],
    evidence: [],
    lineage: [summary, { ...summary, id: 'candidate-2', parent_revision_id: summary.id, revision_no: 2 }],
    decisions: [],
    ...overrides,
  }
}

const EvidenceStub = defineComponent({
  name: 'Mf1EvidencePopover',
  props: { evidence: { type: Array, default: () => [] } },
  emits: ['open-evidence'],
  template: '<button class="evidence-stub" @click="$emit(\'open-evidence\', evidence[0])">查看已绑定原文</button>',
})

const works: Mf1SourceWork[] = [{
  id: 'work-1',
  project_id: 'project-1',
  title: '测试作品',
  author: '作者',
  identity_key: 'a'.repeat(64),
  status: 'active',
  created_at: '2026-08-12T00:00:00Z',
  documents: [{ id: 'doc-1', title: '第一卷', source_format: 'txt' }],
}]

const sourceTree: Mf1SourceTree = {
  document_id: 'doc-1',
  nodes: [],
  chunks: [{
    id: 'chunk-1',
    document_id: 'doc-1',
    node_id: 'node-1',
    chunk_plan_id: 'plan-1',
    ordinal: 1,
    char_start: 0,
    char_end: 120,
    source_slice_sha256: 'b'.repeat(64),
    paragraph_ids: ['paragraph-1'],
  }],
}

function mountPanel(projectId = 'project-1', sourceProps: {
  works?: Mf1SourceWork[]
  sourceTree?: Mf1SourceTree | null
} = { works, sourceTree }) {
  return mount(Mf1CandidatePanel, {
    props: { projectId, ...sourceProps },
    global: { stubs: { Mf1EvidencePopover: EvidenceStub } },
  })
}

async function openFirstCandidate(wrapper: ReturnType<typeof mountPanel>) {
  await flushPromises()
  await wrapper.find('.candidate-list button').trigger('click')
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(candidateApi.fetchProjectCandidates).mockResolvedValue([summary])
  vi.mocked(candidateApi.fetchCandidate).mockResolvedValue(makeDetail())
  vi.mocked(candidateApi.fetchCandidateEvidence).mockResolvedValue([anchor])
})

describe('MF-1B candidate panel', () => {
  it('shows a project empty state without issuing requests', async () => {
    const wrapper = mountPanel('')
    await flushPromises()

    expect(wrapper.text()).toContain('先选择项目')
    expect(candidateApi.fetchProjectCandidates).not.toHaveBeenCalled()
  })

  it('loads and filters the list, then renders raw, parsed, bound and lineage layers', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    expect(candidateApi.fetchProjectCandidates).toHaveBeenCalledWith('project-1', {
      binding_status: '',
      review_state: '',
    })
    const filters = wrapper.findAll('.filters select')
    await filters[0].setValue('exact_ambiguous')
    await flushPromises()
    await filters[1].setValue('pending')
    await flushPromises()
    expect(candidateApi.fetchProjectCandidates).toHaveBeenLastCalledWith('project-1', {
      binding_status: 'exact_ambiguous',
      review_state: 'pending',
    })

    await wrapper.find('.candidate-list button').trigger('click')
    await flushPromises()
    expect(candidateApi.fetchCandidate).toHaveBeenCalledWith('candidate-1')
    expect(candidateApi.fetchCandidateEvidence).toHaveBeenCalledWith('candidate-1')
    expect(wrapper.text()).toContain('RAW · bound')
    expect(wrapper.text()).toContain('PARSED · book-atom-candidate/v1')
    expect(wrapper.text()).toContain('BOUND · 多处逐字命中')
    expect(wrapper.text()).toContain('Revision lineage')
    expect(wrapper.text()).toContain('candidate-2')
  })

  it('submits an ambiguous binding with the candidate revision number', async () => {
    vi.mocked(candidateApi.selectCandidateBinding).mockResolvedValue(makeDetail({
      id: 'candidate-3',
      parent_revision_id: 'candidate-1',
      root_id: 'candidate-1',
      revision_no: 4,
      binding_status: 'manual',
      bindings: [],
      evidence: [],
      lineage: [],
    }))
    const wrapper = mountPanel()
    await openFirstCandidate(wrapper)

    await wrapper.find('input[type="radio"][value="7"]').setValue(true)
    await wrapper.findAll('button').find((button) => button.text() === '提交人工消歧 revision')!.trigger('click')
    await flushPromises()

    expect(candidateApi.selectCandidateBinding).toHaveBeenCalledWith('candidate-1', 3, 7)
    expect(wrapper.text()).toContain('已提交人工消歧 revision')
  })

  it('emits dirty state and saves a JSON payload as a new revision', async () => {
    vi.mocked(candidateApi.createCandidateRevision).mockResolvedValue(makeDetail({
      id: 'candidate-3',
      parent_revision_id: 'candidate-1',
      root_id: 'candidate-1',
      revision_no: 4,
      binding_status: 'exact_unique',
      bindings: [anchor],
      evidence: [anchor],
      lineage: [],
    }))
    const wrapper = mountPanel()
    await openFirstCandidate(wrapper)
    const revisedPayload = { ...payload, title: '人工修订标题' }

    await wrapper.find('.revision-editor textarea').setValue(JSON.stringify(revisedPayload))
    await flushPromises()
    expect(wrapper.emitted('dirty-change')?.at(-1)).toEqual([true])
    await wrapper.findAll('button').find((button) => button.text() === '保存新 revision')!.trigger('click')
    await flushPromises()

    expect(candidateApi.createCandidateRevision).toHaveBeenCalledWith('candidate-1', 3, revisedPayload)
    expect(wrapper.emitted('dirty-change')?.at(-1)).toEqual([false])
    expect(wrapper.text()).toContain('已保存候选 revision 4')
  })

  it('blocks not-found acceptance and sends accepted and revoked decisions using review revisions', async () => {
    vi.mocked(candidateApi.fetchCandidate).mockResolvedValueOnce(makeDetail({
      binding_status: 'not_found',
      bindings: [],
      evidence: [],
    }))
    const blocked = mountPanel()
    await openFirstCandidate(blocked)
    await blocked.find('.decision-panel input[maxlength="120"]').setValue('local-reviewer')
    const blockedAccept = blocked.findAll('button').find((button) => button.text() === '接受')!
    expect(blockedAccept.attributes('disabled')).toBeDefined()
    expect(blocked.text()).toContain('没有逐字证据，不能接受')

    blocked.unmount()
    vi.mocked(candidateApi.fetchCandidate).mockResolvedValue(makeDetail({
      binding_status: 'exact_unique',
      bindings: [anchor],
      evidence: [anchor],
    }))
    vi.mocked(candidateApi.decideCandidate).mockResolvedValue(makeDetail({
      binding_status: 'exact_unique',
      review_state: 'accepted',
      review_revision: 6,
      bindings: [anchor],
      evidence: [anchor],
    }))
    const accepted = mountPanel()
    await openFirstCandidate(accepted)
    await accepted.find('.decision-panel input[maxlength="120"]').setValue(' local-reviewer ')
    await accepted.find('.decision-panel input[maxlength="1000"]').setValue(' 逐字证据成立 ')
    await accepted.findAll('button').find((button) => button.text() === '接受')!.trigger('click')
    await flushPromises()

    expect(candidateApi.decideCandidate).toHaveBeenCalledWith(
      'candidate-1', 5, 'accepted', '逐字证据成立', 'local-reviewer',
    )

    expect(accepted.findAll('button').find((button) => button.text() === '接受')!.attributes('disabled')).toBeDefined()
    expect(accepted.findAll('button').find((button) => button.text() === '拒绝')!.attributes('disabled')).toBeDefined()
    await accepted.findAll('button').find((button) => button.text() === '撤销决策')!.trigger('click')
    await flushPromises()
    expect(candidateApi.decideCandidate).toHaveBeenLastCalledWith(
      'candidate-1', 6, 'revoked', '', 'local-reviewer',
    )
  })

  it('allows a rejected human decision to be revoked back to pending', async () => {
    vi.mocked(candidateApi.fetchCandidate).mockResolvedValue(makeDetail({
      binding_status: 'exact_unique',
      review_state: 'rejected',
      review_revision: 6,
      bindings: [anchor],
      evidence: [anchor],
    }))
    vi.mocked(candidateApi.decideCandidate).mockResolvedValue(makeDetail({
      binding_status: 'exact_unique',
      review_state: 'pending',
      review_revision: 7,
      bindings: [anchor],
      evidence: [anchor],
    }))
    const wrapper = mountPanel()
    await openFirstCandidate(wrapper)
    await wrapper.find('.decision-panel input[maxlength="120"]').setValue('local-reviewer')
    const revoke = wrapper.findAll('button').find((button) => button.text() === '撤销决策')!

    expect(revoke.attributes('disabled')).toBeUndefined()
    await revoke.trigger('click')
    await flushPromises()
    expect(candidateApi.decideCandidate).toHaveBeenCalledWith(
      'candidate-1', 6, 'revoked', '', 'local-reviewer',
    )
  })

  it('forwards the evidence anchor to the workspace integration boundary', async () => {
    vi.mocked(candidateApi.fetchCandidate).mockResolvedValue(makeDetail({
      binding_status: 'exact_unique',
      bindings: [anchor],
      evidence: [anchor],
    }))
    const wrapper = mountPanel()
    await openFirstCandidate(wrapper)
    await wrapper.find('.evidence-stub').trigger('click')

    expect(wrapper.emitted('open-evidence')).toEqual([[anchor]])
  })

  it('requires a model ref for a single-teacher stub and opens its first bound candidate', async () => {
    vi.mocked(candidateApi.importCandidateAttempt).mockResolvedValue({
      attempt: { ...attempt, origin: 'single_teacher_stub', model_ref: 'teacher/model@revision' },
      candidates: [summary],
    })
    const wrapper = mountPanel()
    await flushPromises()
    const importSelects = wrapper.findAll('.import-fields select')
    await importSelects[0].setValue('doc-1')
    expect(wrapper.emitted('load-document')).toEqual([['doc-1']])
    await importSelects[1].setValue('chunk-1')
    await importSelects[2].setValue('single_teacher_stub')
    await wrapper.find('.raw-input textarea').setValue('{"schema":"book-atom-candidate/v1","items":[]}')
    const submit = wrapper.findAll('button').find((button) => button.text() === '导入并解析')!
    expect(submit.attributes('disabled')).toBeDefined()

    await wrapper.find('input[placeholder="single_teacher_stub 时必填"]').setValue(' teacher/model@revision ')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()

    expect(candidateApi.importCandidateAttempt).toHaveBeenCalledWith('project-1', {
      document_id: 'doc-1',
      chunk_id: 'chunk-1',
      origin: 'single_teacher_stub',
      model_ref: 'teacher/model@revision',
      raw_response: '{"schema":"book-atom-candidate/v1","items":[]}',
    })
    expect(candidateApi.fetchProjectCandidates).toHaveBeenCalledTimes(2)
    expect(candidateApi.fetchCandidate).toHaveBeenCalledWith('candidate-1')
    expect(wrapper.text()).toContain('导入完成，已打开首条候选')
  })

  it('keeps a parse-failed attempt visible without trying to open a candidate', async () => {
    vi.mocked(candidateApi.importCandidateAttempt).mockResolvedValue({
      attempt: {
        ...attempt,
        id: 'attempt-failed',
        state: 'parse_failed',
        raw_response: '{bad json',
        parsed_response: null,
        parse_error_code: 'candidate_response_invalid_json',
        parse_error: { message: 'Expecting property name' },
      },
      candidates: [],
    })
    const wrapper = mountPanel()
    await flushPromises()
    const importSelects = wrapper.findAll('.import-fields select')
    await importSelects[0].setValue('doc-1')
    await importSelects[1].setValue('chunk-1')
    await wrapper.find('.raw-input textarea').setValue('{bad json')
    await wrapper.findAll('button').find((button) => button.text() === '导入并解析')!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('attempt-failed · parse_failed')
    expect(wrapper.text()).toContain('candidate_response_invalid_json')
    expect(wrapper.text()).toContain('Expecting property name')
    expect(candidateApi.fetchCandidate).not.toHaveBeenCalled()
  })

  it('offers only authoritative documents and current-document chunks', async () => {
    const wrapper = mountPanel('project-1', {
      works: [{
        ...works[0],
        documents: [
          { id: 'doc-1', title: '第一卷', source_format: 'txt' },
          { document_id: 'doc-2', title: '第二卷', source_format: 'epub' },
        ],
      }],
      sourceTree: {
        ...sourceTree,
        chunks: [
          ...sourceTree.chunks!,
          { ...sourceTree.chunks![0], id: 'chunk-foreign', document_id: 'doc-2', ordinal: 2 },
        ],
      },
    })
    await flushPromises()
    const selects = wrapper.findAll('.import-fields select')
    expect(selects[0].findAll('option').map((option) => option.attributes('value'))).toEqual(['', 'doc-1', 'doc-2'])
    await selects[0].setValue('doc-1')
    expect(selects[1].findAll('option').map((option) => option.attributes('value'))).toEqual(['', 'chunk-1'])
    expect(selects[1].text()).toContain('#1 [0, 120)')
    await selects[1].setValue('chunk-1')
    await selects[0].setValue('doc-2')
    expect((selects[1].element as HTMLSelectElement).value).toBe('')
    expect(wrapper.emitted('load-document')).toEqual([['doc-1'], ['doc-2']])
  })

  it('explains that source selection is required instead of accepting unknown ids', async () => {
    const wrapper = mountPanel('project-1', { works: [], sourceTree: null })
    await flushPromises()
    expect(wrapper.text()).toContain('先回来源页提交/选择文档')
    const selects = wrapper.findAll('.import-fields select')
    expect(selects[0].attributes('disabled')).toBeDefined()
    expect(selects[1].attributes('disabled')).toBeDefined()
  })
})
