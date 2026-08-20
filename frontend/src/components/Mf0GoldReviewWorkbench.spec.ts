import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as goldApi from '@/api/gold'
import { Mf0ApiError, type GoldItemDraft } from '@/api/gold'
import type { Mf0SelectionGeneration } from '@/api/system'

import Mf0GoldReviewWorkbench from './Mf0GoldReviewWorkbench.vue'

vi.mock('@/api/gold', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/api/gold')>()
  return {
    ...original,
    approveGoldRecord: vi.fn(),
    deleteGoldChunk: vi.fn(),
    fetchGoldChunk: vi.fn(),
    fetchGoldOverview: vi.fn(),
    freezeGoldGeneration: vi.fn(),
    restoreGoldChunk: vi.fn(),
    saveGoldRecord: vi.fn(),
  }
})

enableAutoUnmount(afterEach)

const generation: Mf0SelectionGeneration = {
  generation_id: 'mf0-selection-current',
  state: 'frozen',
  partition: 'model_selection',
  training_eligibility: 'never',
  work_count: 5,
  chunk_count: 200,
  root_sha256: 'a'.repeat(64),
  contract_status: 'current',
  manifest_path: 'C:/fixture/manifest.json',
}

const activeLifecycle = {
  state: 'active' as const,
  revision: 0,
  reason: null,
  reviewer_ref: null,
  changed_at: null,
}

const overview = {
  schema: 'model-factory-mf0-selection-gold-overview/v1' as const,
  selection_generation_id: generation.generation_id,
  selection_root_sha256: generation.root_sha256,
  contract_status: 'current' as const,
  progress: {
    total: 200,
    active_total: 200,
    deleted: 0,
    replacement_required: 0,
    approved: 0,
    draft: 0,
    unstarted: 200,
    ready_to_freeze: false,
    empty_approved: 0,
    nonempty_approved: 0,
    approved_items: 0,
    critical_items: 0,
    normal_items: 0,
  },
  next_unapproved_chunk_id: 'chunk-1',
  chunks: [
    {
      chunk_id: 'chunk-1',
      work_id: 'work-1',
      work_title: '作品一',
      work_author: '作者',
      work_ordinal: 0,
      ordinal: 0,
      paragraph_count: 1,
      state: 'unstarted' as const,
      record: null,
      lifecycle: activeLifecycle,
    },
  ],
  deleted_chunks: [],
  frozen_generations: [],
}

const unstartedDetail = {
  schema: 'model-factory-mf0-selection-gold-chunk/v1' as const,
  selection_generation_id: generation.generation_id,
  selection_root_sha256: generation.root_sha256,
  lifecycle: activeLifecycle,
  chunk: {
    chunk_id: 'chunk-1',
    work_id: 'work-1',
    work_title: '作品一',
    work_author: '作者',
    work_ordinal: 0,
    start_cp: 0,
    end_cp: 8,
    paragraphs: [
      { paragraph_id: 'paragraph-1', start_cp: 0, end_cp: 8, quote_sha256: 'b'.repeat(64), text: '甲作出一个决定。' },
    ],
  },
  current_record: null,
  revisions: [],
}

function goldItem(overrides: Partial<GoldItemDraft> = {}): GoldItemDraft {
  return {
    atom_kind: 'decision',
    title: '人物作出决定',
    observation: '人物明确作出决定。',
    interpretation: '',
    applicability: '',
    limitations: '',
    model_quote: '作出一个决定',
    paragraph_id: 'paragraph-1',
    paragraph_offset_start: 1,
    subject_mentions: [],
    observation_confidence: 'confirmed',
    interpretation_confidence: 'inferred',
    importance: 'critical',
    importance_reason: '',
    ...overrides,
  }
}

function recordDetail(
  items: GoldItemDraft[],
  revision = 1,
  state: 'draft' | 'approved' = 'draft',
) {
  return {
    ...unstartedDetail,
    current_record: {
      record_id: `record-${revision}`,
      revision,
      items_count: items.length,
      approved_items_count: state === 'approved' ? items.length : 0,
      state,
      decision_id: state === 'approved' ? `decision-${revision}` : null,
      reviewer_ref: state === 'approved' ? 'local-author' : null,
      approved_at: state === 'approved' ? '2026-08-12T00:00:00Z' : null,
      created_at: '2026-08-12T00:00:00Z',
      items,
    },
    revisions: [],
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  window.localStorage.clear()
  vi.mocked(goldApi.fetchGoldOverview).mockResolvedValue(overview)
  vi.mocked(goldApi.fetchGoldChunk).mockResolvedValue(unstartedDetail)
  vi.stubGlobal('confirm', vi.fn().mockReturnValue(true))
})

describe('MF-0 Gold review workbench', () => {
  it('loads the current generation and displays durable progress', async () => {
    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await flushPromises()
    expect(goldApi.fetchGoldOverview).toHaveBeenCalledWith(generation.generation_id)
    expect(goldApi.fetchGoldChunk).toHaveBeenCalledWith(generation.generation_id, 'chunk-1')
    expect(wrapper.text()).toContain('已批准')
    expect(wrapper.text()).toContain('0/200')
    expect(wrapper.text()).toContain('甲作出一个决定。')
  })

  it('moves an unqualified chunk out of the active queue and advances without deleting history', async () => {
    const secondSummary = {
      ...overview.chunks[0],
      chunk_id: 'chunk-2',
      ordinal: 1,
      work_title: '作品二',
    }
    const initialOverview = { ...overview, chunks: [overview.chunks[0], secondSummary] }
    const deletedLifecycle = {
      state: 'deleted' as const,
      revision: 1,
      reason: '包含序言',
      reviewer_ref: 'local-author',
      changed_at: '2026-08-14T00:00:00Z',
    }
    const afterDelete = {
      ...overview,
      progress: {
        ...overview.progress,
        active_total: 199,
        deleted: 1,
        replacement_required: 1,
        unstarted: 199,
      },
      next_unapproved_chunk_id: 'chunk-2',
      chunks: [secondSummary],
      deleted_chunks: [
        { ...overview.chunks[0], state: 'deleted' as const, lifecycle: deletedLifecycle },
      ],
    }
    const secondDetail = {
      ...unstartedDetail,
      chunk: { ...unstartedDetail.chunk, chunk_id: 'chunk-2', work_title: '作品二' },
    }
    vi.mocked(goldApi.fetchGoldOverview)
      .mockResolvedValueOnce(initialOverview)
      .mockResolvedValueOnce(afterDelete)
    vi.mocked(goldApi.fetchGoldChunk).mockImplementation(async (_generationId, chunkId) =>
      chunkId === 'chunk-2' ? secondDetail : unstartedDetail,
    )
    vi.mocked(goldApi.deleteGoldChunk).mockResolvedValue({
      schema: 'model-factory-mf0-selection-chunk-lifecycle/v1',
      selection_generation_id: generation.generation_id,
      selection_root_sha256: generation.root_sha256,
      chunk_id: 'chunk-1',
      work_id: 'work-1',
      lifecycle: deletedLifecycle,
    })

    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await wrapper.find('.gold-lifecycle-panel textarea').setValue('包含序言')
    const remove = wrapper
      .findAll('button')
      .find((button) => button.text().includes('移出有效队列'))
    await remove!.trigger('click')
    await flushPromises()

    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining('这不是物理删除'))
    expect(goldApi.deleteGoldChunk).toHaveBeenCalledWith(
      generation.generation_id,
      'chunk-1',
      0,
      'local-author',
      '包含序言',
    )
    expect(goldApi.fetchGoldChunk).toHaveBeenLastCalledWith(generation.generation_id, 'chunk-2')
    expect(wrapper.text()).toContain('当前有效 199/200')
    expect(wrapper.text()).toContain('不能把较少条目冒充完整 Gold')
    expect(wrapper.text()).toContain('作品二')
  })

  it('shows removed chunks separately and restores one with its lifecycle CAS revision', async () => {
    const deletedLifecycle = {
      state: 'deleted' as const,
      revision: 1,
      reason: '上下文断裂',
      reviewer_ref: 'local-author',
      changed_at: '2026-08-14T00:00:00Z',
    }
    const activeSummary = {
      ...overview.chunks[0],
      chunk_id: 'chunk-2',
      ordinal: 1,
      work_title: '作品二',
    }
    const deletedSummary = {
      ...overview.chunks[0],
      state: 'deleted' as const,
      lifecycle: deletedLifecycle,
    }
    const withDeleted = {
      ...overview,
      progress: {
        ...overview.progress,
        active_total: 199,
        deleted: 1,
        replacement_required: 1,
        unstarted: 199,
      },
      next_unapproved_chunk_id: 'chunk-2',
      chunks: [activeSummary],
      deleted_chunks: [deletedSummary],
    }
    const afterRestore = {
      ...overview,
      chunks: [overview.chunks[0], activeSummary],
    }
    const deletedDetail = { ...unstartedDetail, lifecycle: deletedLifecycle }
    const activeSecondDetail = {
      ...unstartedDetail,
      chunk: { ...unstartedDetail.chunk, chunk_id: 'chunk-2', work_title: '作品二' },
    }
    vi.mocked(goldApi.fetchGoldOverview)
      .mockResolvedValueOnce(withDeleted)
      .mockResolvedValueOnce(afterRestore)
    vi.mocked(goldApi.fetchGoldChunk).mockImplementation(async (_generationId, chunkId) => {
      if (chunkId === 'chunk-1') {
        return vi.mocked(goldApi.restoreGoldChunk).mock.calls.length ? unstartedDetail : deletedDetail
      }
      return activeSecondDetail
    })
    vi.mocked(goldApi.restoreGoldChunk).mockResolvedValue({
      schema: 'model-factory-mf0-selection-chunk-lifecycle/v1',
      selection_generation_id: generation.generation_id,
      selection_root_sha256: generation.root_sha256,
      chunk_id: 'chunk-1',
      work_id: 'work-1',
      lifecycle: { ...activeLifecycle, revision: 2 },
    })

    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await wrapper.find('.gold-queue-toolbar select').setValue('deleted')
    await wrapper.find('.gold-queue-item').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('该 chunk 已移出有效审核队列')
    await wrapper.find('.gold-lifecycle-panel textarea').setValue('复核后确认切分合格')
    const restore = wrapper
      .findAll('button')
      .find((button) => button.text().includes('恢复到有效队列'))
    await restore!.trigger('click')
    await flushPromises()

    expect(goldApi.restoreGoldChunk).toHaveBeenCalledWith(
      generation.generation_id,
      'chunk-1',
      1,
      'local-author',
      '复核后确认切分合格',
    )
    expect(wrapper.text()).toContain('已恢复到有效审核队列')
    expect(wrapper.text()).not.toContain('已移出 1 个不合格 chunk')
  })

  it('requires explicit empty confirmation before saving and approving in one action', async () => {
    const draftDetail = {
      ...unstartedDetail,
      current_record: {
        record_id: 'record-1',
        revision: 1,
        items_count: 0,
        approved_items_count: 0,
        state: 'draft' as const,
        decision_id: null,
        reviewer_ref: null,
        approved_at: null,
        created_at: '2026-08-12T00:00:00Z',
        items: [],
      },
      revisions: [],
    }
    vi.mocked(goldApi.saveGoldRecord).mockResolvedValue(draftDetail)
    vi.mocked(goldApi.approveGoldRecord).mockResolvedValue({
      ...draftDetail,
      current_record: { ...draftDetail.current_record, state: 'approved' as const },
    })
    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    const approve = wrapper
      .findAll('button')
      .find((button) => button.text().includes('保存、批准并继续'))
    expect(approve?.attributes('disabled')).toBeDefined()
    const confirmation = wrapper.find('.gold-empty-confirm input')
    await confirmation.setValue(true)
    await approve!.trigger('click')
    await flushPromises()
    expect(goldApi.saveGoldRecord).toHaveBeenCalledWith(generation.generation_id, 'chunk-1', 0, [])
    expect(goldApi.approveGoldRecord).toHaveBeenCalledWith(
      generation.generation_id,
      'record-1',
      'local-author',
      true,
    )
  })

  it('saves, approves, and advances to the next unapproved chunk', async () => {
    const original = goldItem()
    const firstDetail = recordDetail([original])
    const saved = recordDetail([{ ...original, title: '已核准的新标题' }], 2)
    const approved = recordDetail(saved.current_record.items, 2, 'approved')
    const secondDetail = {
      ...unstartedDetail,
      chunk: { ...unstartedDetail.chunk, chunk_id: 'chunk-2', work_title: '作品二' },
    }
    const initialOverview = {
      ...overview,
      chunks: [
        { ...overview.chunks[0], state: 'draft' as const },
        { ...overview.chunks[0], chunk_id: 'chunk-2', ordinal: 1 },
      ],
    }
    const advancedOverview = {
      ...initialOverview,
      progress: { ...overview.progress, approved: 1, draft: 0, unstarted: 199 },
      next_unapproved_chunk_id: 'chunk-2',
      chunks: [
        { ...initialOverview.chunks[0], state: 'approved' as const },
        initialOverview.chunks[1],
      ],
    }
    vi.mocked(goldApi.fetchGoldOverview)
      .mockResolvedValueOnce(initialOverview)
      .mockResolvedValueOnce(advancedOverview)
    vi.mocked(goldApi.fetchGoldChunk).mockImplementation(async (_generationId, chunkId) =>
      chunkId === 'chunk-2' ? secondDetail : firstDetail,
    )
    vi.mocked(goldApi.saveGoldRecord).mockResolvedValue(saved)
    vi.mocked(goldApi.approveGoldRecord).mockResolvedValue(approved)

    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await wrapper.find('input[maxlength="240"]').setValue('已核准的新标题')
    const combined = wrapper
      .findAll('button')
      .find((button) => button.text().includes('保存、批准并继续'))
    await combined!.trigger('click')
    await flushPromises()
    await flushPromises()

    expect(goldApi.saveGoldRecord).toHaveBeenCalledWith(
      generation.generation_id,
      'chunk-1',
      1,
      expect.arrayContaining([expect.objectContaining({ title: '已核准的新标题' })]),
    )
    expect(goldApi.approveGoldRecord).toHaveBeenCalledWith(
      generation.generation_id,
      'record-2',
      'local-author',
      false,
    )
    expect(goldApi.fetchGoldChunk).toHaveBeenLastCalledWith(generation.generation_id, 'chunk-2')
    expect(wrapper.text()).toContain('已进入下一条未批准 chunk')
    expect(wrapper.text()).toContain('作品二')
  })

  it('reports a durable saved revision when the following approval fails', async () => {
    const original = goldItem()
    const firstDetail = recordDetail([original])
    const saved = recordDetail([{ ...original, title: '已保存待批准' }], 2)
    vi.mocked(goldApi.fetchGoldChunk).mockResolvedValue(firstDetail)
    vi.mocked(goldApi.saveGoldRecord).mockResolvedValue(saved)
    vi.mocked(goldApi.approveGoldRecord).mockRejectedValue(
      new Mf0ApiError(409, {
        code: 'gold_record_stale',
        message: '只能批准当前最新 revision',
        request_id: 'approve-stale',
      }),
    )
    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await wrapper.find('input[maxlength="240"]').setValue('已保存待批准')
    const combined = wrapper
      .findAll('button')
      .find((button) => button.text().includes('保存、批准并继续'))
    await combined!.trigger('click')
    await flushPromises()

    expect(goldApi.saveGoldRecord).toHaveBeenCalledTimes(1)
    expect(goldApi.approveGoldRecord).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('revision 2 已保存，但批准失败')
    expect(wrapper.text()).toContain('approve-stale')
    expect(wrapper.find('input[maxlength="240"]').element).toHaveProperty('value', '已保存待批准')
  })

  it('preserves approval and refresh failures after the revision was durably saved', async () => {
    const original = goldItem()
    const firstDetail = recordDetail([original])
    const saved = recordDetail([{ ...original, title: '已保存待批准' }], 2)
    vi.mocked(goldApi.fetchGoldOverview)
      .mockResolvedValueOnce(overview)
      .mockRejectedValueOnce(
        new Mf0ApiError(503, {
          code: 'projection_unavailable',
          message: '进度暂不可读取',
          request_id: 'refresh-after-approval-failure',
        }),
      )
    vi.mocked(goldApi.fetchGoldChunk).mockResolvedValue(firstDetail)
    vi.mocked(goldApi.saveGoldRecord).mockResolvedValue(saved)
    vi.mocked(goldApi.approveGoldRecord).mockRejectedValue(
      new Mf0ApiError(409, {
        code: 'gold_record_stale',
        message: '只能批准当前最新 revision',
        request_id: 'approve-stale-before-refresh',
      }),
    )

    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await wrapper.find('input[maxlength="240"]').setValue('已保存待批准')
    const combined = wrapper
      .findAll('button')
      .find((button) => button.text().includes('保存、批准并继续'))
    await combined!.trigger('click')
    await flushPromises()

    expect(goldApi.saveGoldRecord).toHaveBeenCalledTimes(1)
    expect(goldApi.approveGoldRecord).toHaveBeenCalledTimes(1)
    expect(goldApi.fetchGoldOverview).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('revision 2 已保存，但批准失败')
    expect(wrapper.text()).toContain('approve-stale-before-refresh')
    expect(wrapper.text()).toContain('同时进度刷新失败')
    expect(wrapper.text()).toContain('refresh-after-approval-failure')
  })

  it('supports Ctrl+Enter for the same explicit save-and-approve action', async () => {
    const draft = recordDetail([])
    vi.mocked(goldApi.saveGoldRecord).mockResolvedValue(draft)
    vi.mocked(goldApi.approveGoldRecord).mockResolvedValue(
      recordDetail([], 1, 'approved'),
    )
    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await wrapper.find('.gold-empty-confirm input').setValue(true)
    window.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', ctrlKey: true, bubbles: true }),
    )
    await flushPromises()

    expect(goldApi.saveGoldRecord).toHaveBeenCalledWith(generation.generation_id, 'chunk-1', 0, [])
    expect(goldApi.approveGoldRecord).toHaveBeenCalledWith(
      generation.generation_id,
      'record-1',
      'local-author',
      true,
    )
  })

  it('ignores review shortcuts in editable controls and during IME composition', async () => {
    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await wrapper.find('.gold-empty-confirm input').setValue(true)

    const editableTargets: HTMLElement[] = [
      document.createElement('input'),
      document.createElement('textarea'),
      document.createElement('select'),
      document.createElement('div'),
    ]
    Object.defineProperty(editableTargets[3], 'isContentEditable', { value: true })
    for (const target of editableTargets) {
      document.body.appendChild(target)
      target.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', ctrlKey: true, bubbles: true }),
      )
      target.dispatchEvent(
        new KeyboardEvent('keydown', { key: 's', ctrlKey: true, bubbles: true }),
      )
      target.remove()
    }
    const composing = new KeyboardEvent('keydown', {
      key: 'Enter',
      ctrlKey: true,
      bubbles: true,
    })
    Object.defineProperty(composing, 'isComposing', { value: true })
    window.dispatchEvent(composing)
    await flushPromises()

    expect(goldApi.saveGoldRecord).not.toHaveBeenCalled()
    expect(goldApi.approveGoldRecord).not.toHaveBeenCalled()
  })

  it('supports Ctrl+S from a non-editable target', async () => {
    const saved = recordDetail([])
    vi.mocked(goldApi.saveGoldRecord).mockResolvedValue(saved)
    mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    const nonEditable = document.createElement('div')
    document.body.appendChild(nonEditable)
    const shortcut = new KeyboardEvent('keydown', {
      key: 's',
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    })
    nonEditable.dispatchEvent(shortcut)
    await flushPromises()
    nonEditable.remove()

    expect(shortcut.defaultPrevented).toBe(true)
    expect(goldApi.saveGoldRecord).toHaveBeenCalledTimes(1)
    expect(goldApi.saveGoldRecord).toHaveBeenCalledWith(
      generation.generation_id,
      'chunk-1',
      0,
      [],
    )
    expect(goldApi.approveGoldRecord).not.toHaveBeenCalled()
  })

  it('keeps the approved receipt visible when automatic navigation fails', async () => {
    const original = goldItem()
    const draft = recordDetail([original])
    const approved = recordDetail([original], 1, 'approved')
    const twoChunkOverview = {
      ...overview,
      next_unapproved_chunk_id: 'chunk-2',
      chunks: [
        { ...overview.chunks[0], state: 'draft' as const },
        { ...overview.chunks[0], chunk_id: 'chunk-2', ordinal: 1 },
      ],
    }
    vi.mocked(goldApi.fetchGoldOverview).mockResolvedValue(twoChunkOverview)
    vi.mocked(goldApi.fetchGoldChunk)
      .mockResolvedValueOnce(draft)
      .mockRejectedValueOnce(
        new Mf0ApiError(503, {
          code: 'chunk_projection_unavailable',
          message: '下一条暂不可读取',
          request_id: 'next-chunk-failed',
        }),
      )
    vi.mocked(goldApi.approveGoldRecord).mockResolvedValue(approved)
    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    const approve = wrapper.findAll('button').find((button) => button.text() === '批准并继续')
    await approve!.trigger('click')
    await flushPromises()

    expect(goldApi.approveGoldRecord).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('revision 1 已保存并人工批准')
    expect(wrapper.text()).toContain('自动进入下一条失败')
    expect(wrapper.text()).toContain('next-chunk-failed')
  })

  it('does not expose Gold authoring for superseded generations', async () => {
    const wrapper = mount(Mf0GoldReviewWorkbench, {
      props: { generations: [{ ...generation, contract_status: 'superseded' }] },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('旧契约 generation 不能进入 Gold 审核')
    expect(goldApi.fetchGoldOverview).not.toHaveBeenCalled()
  })

  it('offers durable save-then-approve while dirty but still blocks freeze and close', async () => {
    const original = goldItem()
    const firstDetail = recordDetail([original])
    const saved = recordDetail([{ ...original, title: '修改后的决定' }], 2)
    vi.mocked(goldApi.fetchGoldChunk).mockResolvedValue(firstDetail)
    vi.mocked(goldApi.fetchGoldOverview).mockResolvedValue({
      ...overview,
      progress: { ...overview.progress, ready_to_freeze: true },
    })
    vi.mocked(goldApi.saveGoldRecord).mockResolvedValue(saved)

    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    await wrapper.find('input[maxlength="240"]').setValue('修改后的决定')

    expect(wrapper.text()).toContain('当前 record 有未保存修改')
    const approve = wrapper
      .findAll('button')
      .find((button) => button.text().includes('保存、批准并继续'))
    const freeze = wrapper.findAll('button').find((button) => button.text() === '冻结 Gold')
    expect(approve?.attributes('disabled')).toBeUndefined()
    expect(freeze?.attributes('disabled')).toBeDefined()
    expect(
      (wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose(),
    ).toBe(false)

    const save = wrapper.findAll('button').find((button) => button.text().includes('保存为新'))
    await save!.trigger('click')
    await flushPromises()

    expect(goldApi.saveGoldRecord).toHaveBeenCalledWith(
      generation.generation_id,
      'chunk-1',
      1,
      expect.arrayContaining([expect.objectContaining({ title: '修改后的决定' })]),
    )
    expect(wrapper.text()).not.toContain('当前 record 有未保存修改')
    expect(
      (wrapper.vm as unknown as { flushBeforeClose: () => boolean }).flushBeforeClose(),
    ).toBe(true)
    const approveAfterSave = wrapper
      .findAll('button')
      .find((button) => button.text().includes('批准并继续'))
    expect(approveAfterSave?.attributes('disabled')).toBeUndefined()
  })

  it('requires explicit confirmation before dirty chunk, generation, or refresh navigation', async () => {
    const secondGeneration = { ...generation, generation_id: 'mf0-selection-current-2' }
    const original = goldItem()
    const firstDetail = recordDetail([original])
    const secondDetail = {
      ...recordDetail([original]),
      chunk: { ...unstartedDetail.chunk, chunk_id: 'chunk-2' },
    }
    const twoChunkOverview = {
      ...overview,
      chunks: [
        overview.chunks[0],
        { ...overview.chunks[0], chunk_id: 'chunk-2', ordinal: 1 },
      ],
    }
    vi.mocked(goldApi.fetchGoldOverview).mockResolvedValue(twoChunkOverview)
    vi.mocked(goldApi.fetchGoldChunk).mockImplementation(async (_generationId, chunkId) =>
      chunkId === 'chunk-2' ? secondDetail : firstDetail,
    )
    const confirm = vi.mocked(window.confirm)
    confirm.mockReturnValue(false)

    const wrapper = mount(Mf0GoldReviewWorkbench, {
      props: { generations: [generation, secondGeneration] },
    })
    await flushPromises()
    await wrapper.find('input[maxlength="240"]').setValue('未保存修改')

    const secondChunk = wrapper
      .findAll('.gold-queue-item')
      .find((button) => button.text().includes('002'))
    await secondChunk!.trigger('click')
    await flushPromises()
    expect(goldApi.fetchGoldChunk).toHaveBeenCalledTimes(1)
    expect(wrapper.find('input[maxlength="240"]').element).toHaveProperty('value', '未保存修改')

    const overviewCalls = vi.mocked(goldApi.fetchGoldOverview).mock.calls.length
    const refresh = wrapper.findAll('button').find((button) => button.text() === '刷新')
    await refresh!.trigger('click')
    await flushPromises()
    expect(goldApi.fetchGoldOverview).toHaveBeenCalledTimes(overviewCalls)

    const generationSelect = wrapper.find('.gold-toolbar select')
    await generationSelect.setValue(secondGeneration.generation_id)
    await flushPromises()
    expect(goldApi.fetchGoldOverview).not.toHaveBeenCalledWith(secondGeneration.generation_id)
    expect((generationSelect.element as HTMLSelectElement).value).toBe(generation.generation_id)

    confirm.mockReturnValue(true)
    await secondChunk!.trigger('click')
    await flushPromises()
    expect(goldApi.fetchGoldChunk).toHaveBeenLastCalledWith(generation.generation_id, 'chunk-2')
    expect(wrapper.text()).not.toContain('当前 record 有未保存修改')
  })

  it('reports a successful save separately when the projection refresh fails', async () => {
    const draftDetail = recordDetail([], 1)
    vi.mocked(goldApi.fetchGoldOverview)
      .mockResolvedValueOnce(overview)
      .mockRejectedValueOnce(
        new Mf0ApiError(503, {
          code: 'projection_unavailable',
          message: '进度暂不可用',
          request_id: 'request-refresh',
        }),
      )
    vi.mocked(goldApi.saveGoldRecord).mockResolvedValue(draftDetail)

    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    const save = wrapper.findAll('button').find((button) => button.text().includes('保存空 record'))
    await save!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('已创建 revision 1')
    expect(wrapper.text()).toContain('操作已成功但进度刷新失败')
    expect(wrapper.text()).not.toContain('保存 Gold revision 失败')
    expect(goldApi.saveGoldRecord).toHaveBeenCalledTimes(1)
  })

  it('renders structured validation details so a field error is actionable', async () => {
    vi.mocked(goldApi.saveGoldRecord).mockRejectedValue(
      new Mf0ApiError(422, {
        code: 'request_validation_error',
        message: '请求参数无效',
        details: {
          issues: [
            {
              location: ['body', 'items', 0, 'subject_mentions', 0, 'name'],
              message: 'String should have at least 1 character',
            },
          ],
        },
        request_id: 'request-validation',
      }),
    )
    const wrapper = mount(Mf0GoldReviewWorkbench, { props: { generations: [generation] } })
    await flushPromises()
    const save = wrapper.findAll('button').find((button) => button.text().includes('保存空 record'))
    await save!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('body.items.0.subject_mentions.0.name')
    expect(wrapper.text()).toContain('String should have at least 1 character')
    expect(wrapper.text()).toContain('request-validation')
  })
})
