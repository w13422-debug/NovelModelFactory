import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as partitionApi from '@/api/partitions'
import * as projectApi from '@/api/projects'
import * as sourceApi from '@/api/sources'
import * as teacherApi from '@/api/teachers'
import Mf1SourceWorkspace from './Mf1SourceWorkspace.vue'

vi.mock('@/api/projects')
vi.mock('@/api/sources')
vi.mock('@/api/partitions')
vi.mock('@/api/teachers')

const project = { id: 'project-1', name: '测试项目', root_relpath: 'projects/project-1', mode: 'book_atom_extraction' as const, language: 'zh-CN' as const, revision: 1, created_at: '2026-08-12T00:00:00Z' }
const work = { id: 'work-1', project_id: 'project-1', title: '甲', author: '乙', identity_key: 'a'.repeat(64), status: 'active', created_at: '2026-08-12T00:00:00Z', document_id: 'doc-1', source_format: 'txt' as const, canonical_sha256: 'b'.repeat(64) }
const multiDocumentWork = {
  ...work,
  documents: [
    { id: 'doc-1', title: '第一卷 TXT', source_format: 'txt' as const, canonical_sha256: 'b'.repeat(64) },
    { id: 'doc-2', title: '第二卷 EPUB', source_format: 'epub' as const, canonical_sha256: 'c'.repeat(64) },
  ],
}
const openBlockIssue = {
  id: 'issue-block-1',
  code: 'chapter_boundary_uncertain',
  severity: 'block' as const,
  message: '章节边界需要人工确认',
  decision: 'open' as const,
}
const importSession = {
  id: 'import-1',
  project_id: 'project-1',
  request_key: 'request-1',
  state: 'preflight',
  revision: 1,
  title: '甲',
  author: '乙',
  issues: [openBlockIssue],
}
const plan = { id: 'plan-1', project_id: 'project-1', generation_no: 1, state: 'draft' as const, revision: 1, assignments: [] }

function deferred<T>() {
  let resolve: (value: T) => void = () => undefined
  const promise = new Promise<T>((next) => {
    resolve = next
  })
  return { promise, resolve }
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('crypto', { randomUUID: vi.fn(() => 'request-1') })
  vi.mocked(projectApi.fetchProjects).mockResolvedValue([project])
  vi.mocked(projectApi.fetchProjectSources).mockResolvedValue([work])
  vi.mocked(sourceApi.fetchSourceImportTree).mockResolvedValue({ nodes: [] })
  vi.mocked(sourceApi.fetchSourceTree).mockResolvedValue({ nodes: [], paragraphs: [{ id: 'p-1', document_id: 'doc-1', node_id: 'n-1', ordinal: 1, text: '段落证据', char_start: 0, char_end: 4, locator: {} }] })
  vi.mocked(sourceApi.fetchSourceParagraph).mockResolvedValue({ id: 'p-1', document_id: 'doc-1', node_id: 'n-1', ordinal: 1, text: '段落证据', char_start: 0, char_end: 4, locator: {} })
  vi.mocked(sourceApi.fetchParagraphCandidateLinks).mockResolvedValue([])
  vi.mocked(partitionApi.fetchPartitionPlans).mockResolvedValue([])
  vi.mocked(partitionApi.fetchPartitionPlan).mockResolvedValue(plan)
  vi.mocked(teacherApi.fetchTeacherProviders).mockResolvedValue([])
  vi.mocked(teacherApi.fetchTeacherProfiles).mockResolvedValue([])
  vi.mocked(teacherApi.fetchDistillationBatches).mockResolvedValue([])
  vi.mocked(teacherApi.fetchReviewQueue).mockResolvedValue({
    items: [],
    summary: { total: 0, low: 0, medium: 0, high: 0, ready_for_human: 0, failed: 0, pending: 0 },
  })
})

afterEach(() => {
  delete window.pywebview
})

describe('MF-1A source workspace', () => {
  it('integrates the MF-3 teacher workbench and binds it to the selected project', async () => {
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.findAll('button').find((item) => item.text() === '多教师蒸馏')!.trigger('click')
    await flushPromises()

    expect(wrapper.find('[aria-label="MF-3 多教师蒸馏工作台"]').exists()).toBe(true)
    expect(teacherApi.fetchDistillationBatches).toHaveBeenCalledWith('project-1')
    expect(wrapper.text()).toContain('Provider 与 API Key')
    expect(wrapper.text()).toContain('Teacher profile')
  })

  it('blocks a tab switch while the MF-3 workbench is dirty and allows it after the draft is saved', async () => {
    vi.mocked(teacherApi.createTeacherProvider).mockResolvedValue({
      id: 'provider-new', name: '已保存 Provider', kind: 'ollama', deployment: 'local',
      base_url: 'http://127.0.0.1:11434/v1', config: {}, has_credential: false,
      enabled: 1, revision: 1, created_at: '', updated_at: '',
    })
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.findAll('button').find((item) => item.text() === '多教师蒸馏')!.trigger('click')
    await flushPromises()
    await wrapper.find('.provider-panel input').setValue('未保存 Provider')

    await wrapper.findAll('button').find((item) => item.text() === '来源与分区')!.trigger('click')
    expect(wrapper.find('[aria-label="MF-3 多教师蒸馏工作台"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('请先保存或撤销多教师蒸馏中的修改')

    await wrapper.find('.provider-panel select').setValue('ollama')
    await wrapper.find('.create-provider').trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find((item) => item.text() === '来源与分区')!.trigger('click')
    expect(wrapper.find('[aria-label="MF-3 多教师蒸馏工作台"]').exists()).toBe(false)
  })

  it('requires an explicit block decision before commit, then commits and opens formal evidence', async () => {
    vi.mocked(sourceApi.createSourcePreflight).mockResolvedValue(importSession)
    vi.mocked(sourceApi.decideSourceIssue).mockResolvedValue({
      ...importSession,
      revision: 2,
      issues: [{ ...openBlockIssue, decision: 'accepted' }],
    })
    vi.mocked(sourceApi.commitSourceImport).mockResolvedValue({
      ...importSession,
      state: 'committed',
      revision: 3,
      committed_document_id: 'doc-1',
      issues: [{ ...openBlockIssue, decision: 'accepted' }],
    })
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    expect(wrapper.text()).toContain('测试项目')
    const inputs = wrapper.findAll('input')
    await inputs[1].setValue('C:\\novels\\甲.txt')
    await inputs[2].setValue('甲')
    await wrapper.findAll('button').find((item) => item.text() === '运行预检')!.trigger('click')
    await flushPromises()
    expect(sourceApi.createSourcePreflight).toHaveBeenCalledWith('project-1', expect.objectContaining({
      request_key: 'request-1', source_format: 'txt',
    }))
    expect((wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose()).toBe(false)
    const commit = wrapper.findAll('button').find((item) => item.text() === '提交来源')!
    expect(commit.attributes('disabled')).toBeDefined()
    await wrapper.findAll('button').find((item) => item.text() === '接受')!.trigger('click')
    await flushPromises()
    expect(sourceApi.decideSourceIssue).toHaveBeenCalledWith('import-1', 'issue-block-1', 1, 'accepted')
    expect(wrapper.text()).toContain('已接受')
    expect(commit.attributes('disabled')).toBeUndefined()
    await wrapper.findAll('button').find((item) => item.text() === '提交来源')!.trigger('click')
    await flushPromises()
    expect(sourceApi.commitSourceImport).toHaveBeenCalledWith('import-1', 2)
    expect((wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose()).toBe(true)
    expect(sourceApi.fetchSourceTree).toHaveBeenCalledWith('doc-1')
    expect(wrapper.text()).toContain('段落证据')

    const paragraphInput = wrapper.find('input[placeholder="正式段落 ID（source-paragraphs/{id}）"]')
    await paragraphInput.setValue('p-1')
    await wrapper.findAll('button').find((item) => item.text() === '查看段落证据')!.trigger('click')
    await flushPromises()
    expect(sourceApi.fetchSourceParagraph).toHaveBeenCalledWith('p-1')
  })

  it('discards a preflight session by its current revision and releases the close gate', async () => {
    vi.mocked(sourceApi.createSourcePreflight).mockResolvedValue({ ...importSession, issues: [] })
    vi.mocked(sourceApi.discardSourceImport).mockResolvedValue({
      ...importSession,
      state: 'discarded',
      revision: 2,
      issues: [],
    })
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.findAll('input')[1].setValue('C:\\novels\\丢弃.txt')
    await wrapper.findAll('button').find((item) => item.text() === '运行预检')!.trigger('click')
    await flushPromises()
    expect((wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose()).toBe(false)
    await wrapper.findAll('button').find((item) => item.text() === '丢弃预检')!.trigger('click')
    await flushPromises()
    expect(sourceApi.discardSourceImport).toHaveBeenCalledWith('import-1', 1)
    expect((wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose()).toBe(true)
    expect(wrapper.text()).toContain('已丢弃未提交的来源预检')
  })

  it('reviews only node title and confidence while rendering kind as read-only', async () => {
    const node = {
      id: 'node-1',
      document_id: 'doc-1',
      kind: 'chapter' as const,
      ordinal: 1,
      title: '原章节',
      char_start: 0,
      char_end: 10,
      body_start: 4,
      body_end: 10,
      parent_id: null,
      confidence: 'uncertain' as const,
      locator: {},
    }
    vi.mocked(sourceApi.createSourcePreflight).mockResolvedValue({
      ...importSession,
      issues: [],
      nodes: [node],
    })
    vi.mocked(sourceApi.fetchSourceImportTree).mockResolvedValue({ nodes: [node], revision: 1 })
    vi.mocked(sourceApi.updateSourceNode).mockImplementation(async (_importId, _nodeId, revision, editable) => ({
      ...importSession,
      revision: revision + 1,
      issues: [],
      nodes: [{ ...node, ...editable }],
    }))
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.findAll('input')[1].setValue('C:\\novels\\review.txt')
    await wrapper.findAll('button').find((item) => item.text() === '运行预检')!.trigger('click')
    await flushPromises()

    const row = wrapper.find('.node-row')
    expect(row.text()).toContain('章 1')
    expect(row.findAll('select')).toHaveLength(1)
    await row.find('input').setValue('人工标题')
    await flushPromises()
    expect(sourceApi.updateSourceNode).toHaveBeenLastCalledWith(
      'import-1',
      'node-1',
      1,
      { title: '人工标题' },
    )

    await wrapper.find('.node-row select').setValue('confirmed')
    await flushPromises()
    expect(sourceApi.updateSourceNode).toHaveBeenLastCalledWith(
      'import-1',
      'node-1',
      2,
      { confidence: 'confirmed' },
    )
    expect(vi.mocked(sourceApi.updateSourceNode).mock.calls.flatMap((call) => Object.keys(call[3]))).not.toContain('kind')
  })

  it('blocks close while a preflight request is in flight', async () => {
    const pending = deferred<typeof importSession>()
    vi.mocked(sourceApi.createSourcePreflight).mockReturnValue(pending.promise)
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.findAll('input')[1].setValue('C:\\novels\\处理中.txt')
    await wrapper.findAll('button').find((item) => item.text() === '运行预检')!.trigger('click')
    expect((wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose()).toBe(false)
    pending.resolve({ ...importSession, issues: [] })
    await flushPromises()
  })

  it('uses the desktop file dialog for an EPUB instead of requiring a typed absolute path', async () => {
    const picker = vi.fn().mockResolvedValue(['C:\\temp\\ignored.md', 'D:\\novels\\实战.epub'])
    window.pywebview = {
      api: {
        select_source_files: picker,
        select_model_selection_files: vi.fn(),
        select_ssh_identity_file: vi.fn(),
        select_llama_cli_executable: vi.fn(),
      },
    }
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.findAll('button').find((item) => item.text() === '选择文件')!.trigger('click')
    await flushPromises()

    expect(picker).toHaveBeenCalledOnce()
    const sourcePath = wrapper.findAll('input')[1]
    expect((sourcePath.element as HTMLInputElement).value).toBe('D:\\novels\\实战.epub')
    expect((wrapper.findAll('input')[2].element as HTMLInputElement).value).toBe('实战')
    expect((wrapper.find('select').element as HTMLSelectElement).value).toBe('epub')
  })

  it('opens a formal paragraph directly from the returned tree, with ID lookup retained as advanced input', async () => {
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.find('.document-list button').trigger('click')
    await flushPromises()

    const paragraph = wrapper.find('.paragraphs li button')
    expect(paragraph.exists()).toBe(true)
    expect(paragraph.text()).toContain('段落证据')
    await paragraph.trigger('click')
    await flushPromises()
    expect(sourceApi.fetchSourceParagraph).toHaveBeenCalledWith('p-1')
    expect(wrapper.find('[aria-label="已选段落证据"]').text()).toContain('段落证据')
    expect(wrapper.find('summary').text()).toContain('高级')
  })

  it('returns candidate evidence to its formal paragraph and highlights Unicode code-point ranges', async () => {
    vi.mocked(sourceApi.fetchSourceTree).mockResolvedValue({
      nodes: [],
      paragraphs: [{
        id: 'p-emoji', document_id: 'doc-1', node_id: 'n-1', ordinal: 1,
        text: '甲😀逐字证据乙', char_start: 100, char_end: 107, locator: {},
      }],
    })
    vi.mocked(sourceApi.fetchSourceParagraph).mockResolvedValue({
      id: 'p-emoji', document_id: 'doc-1', node_id: 'n-1', ordinal: 1,
      text: '甲😀逐字证据乙', char_start: 100, char_end: 107, locator: {},
    })
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()

    const vm = wrapper.vm as unknown as { openEvidence: (anchor: unknown) => void }
    vm.openEvidence({
      document_id: 'doc-1', paragraph_id: 'p-emoji', char_start: 102, char_end: 106,
      source_quote: '逐字证据',
    })
    await flushPromises()

    expect(sourceApi.fetchSourceTree).toHaveBeenCalledWith('doc-1')
    expect(sourceApi.fetchSourceParagraph).toHaveBeenCalledWith('p-emoji')
    expect(wrapper.find('[data-paragraph-id="p-emoji"] mark').text()).toBe('逐字证据')
    expect(wrapper.text()).toContain('甲😀')
  })

  it('follows paragraph backlinks to the current candidate and can request revision history', async () => {
    vi.mocked(sourceApi.fetchParagraphCandidateLinks)
      .mockResolvedValue([{
        candidate: {
          id: 'candidate-current', attempt_id: 'attempt-1', project_id: 'project-1',
          document_id: 'doc-1', chunk_id: 'chunk-1', root_id: 'root-1',
          parent_revision_id: 'candidate-old', revision_no: 2, ordinal: 1,
          binding_status: 'exact_unique', review_state: 'accepted', review_revision: 2,
          title: '当前原子', atom_kind: 'dialogue', is_current: true,
        },
        binding: {
          document_id: 'doc-1', paragraph_id: 'p-1', char_start: 0, char_end: 4,
          source_quote: '段落证据', binding_ordinal: 1, method: 'exact',
        },
      }])
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.find('.document-list button').trigger('click')
    await flushPromises()

    expect(wrapper.find('[aria-label="引用本段的原子候选"]').text()).toContain('当前原子')
    await wrapper.find('[aria-label="引用本段的原子候选"] input[type="checkbox"]').setValue(true)
    await flushPromises()
    expect(sourceApi.fetchParagraphCandidateLinks).toHaveBeenLastCalledWith('p-1', true)

    await wrapper.find('[aria-label="引用本段的原子候选"] button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[aria-label="MF-1B 原子候选审核"]').exists()).toBe(true)
  })

  it('lists every document of one work for independent evidence lookup while retaining work-based partitions', async () => {
    vi.mocked(projectApi.fetchProjectSources).mockResolvedValue([multiDocumentWork])
    vi.mocked(partitionApi.createPartitionPlan).mockResolvedValue(plan)
    vi.mocked(partitionApi.savePartitionAssignments).mockResolvedValue({
      ...plan,
      revision: 2,
      assignments: [{ work_id: 'work-1', partition: 'train', reason: '', title: '甲', author: '乙' }],
    })
    vi.mocked(sourceApi.fetchSourceTree).mockImplementation(async (documentId) => ({
      nodes: [],
      paragraphs: [{
        id: `paragraph-${documentId}`,
        document_id: documentId,
        node_id: 'n-1',
        ordinal: 1,
        text: `证据 ${documentId}`,
        char_start: 0,
        char_end: 8,
        locator: {},
      }],
    }))
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()

    expect(wrapper.text()).toContain('第一卷 TXT')
    expect(wrapper.text()).toContain('第二卷 EPUB')
    const documentButtons = wrapper.findAll('.document-list button')
    expect(documentButtons).toHaveLength(2)
    await documentButtons[1].trigger('click')
    await flushPromises()
    expect(sourceApi.fetchSourceTree).toHaveBeenCalledWith('doc-2')
    expect(wrapper.text()).toContain('证据 doc-2')

    await wrapper.findAll('button').find((item) => item.text() === '新建草案')!.trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find((item) => item.text() === '载入所有作品')!.trigger('click')
    await wrapper.findAll('button').find((item) => item.text() === '保存 assignments')!.trigger('click')
    await flushPromises()
    expect(partitionApi.savePartitionAssignments).toHaveBeenCalledWith(
      'plan-1',
      1,
      [expect.objectContaining({ work_id: 'work-1' })],
    )
  })

  it('saves and freezes a partition plan only after assignments are saved', async () => {
    vi.mocked(partitionApi.createPartitionPlan).mockResolvedValue(plan)
    vi.mocked(partitionApi.savePartitionAssignments).mockResolvedValue({ ...plan, revision: 2, assignments: [{ work_id: 'doc-1', partition: 'train', reason: '', title: '甲', author: '乙' }] })
    vi.mocked(partitionApi.freezePartitionPlan).mockResolvedValue({ ...plan, state: 'frozen', revision: 3, assignments: [{ work_id: 'doc-1', partition: 'train', reason: '', title: '甲', author: '乙' }], root_sha256: 'root-1' })
    const wrapper = mount(Mf1SourceWorkspace)
    await flushPromises()
    await flushPromises()
    await wrapper.findAll('button').find((item) => item.text() === '新建草案')!.trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find((item) => item.text() === '载入所有作品')!.trigger('click')
    expect((wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose()).toBe(false)
    const freezeBeforeSave = wrapper.findAll('button').find((item) => item.text() === '冻结计划')!
    expect(freezeBeforeSave.attributes('disabled')).toBeDefined()
    await wrapper.findAll('button').find((item) => item.text() === '保存 assignments')!.trigger('click')
    await flushPromises()
    expect(partitionApi.savePartitionAssignments).toHaveBeenCalledWith('plan-1', 1, expect.any(Array))
    await wrapper.findAll('button').find((item) => item.text() === '冻结计划')!.trigger('click')
    await flushPromises()
    expect(partitionApi.freezePartitionPlan).toHaveBeenCalledWith('plan-1', 2)
    expect(wrapper.text()).toContain('已经冻结')
    expect((wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose()).toBe(true)
  })
})
