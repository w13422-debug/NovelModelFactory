import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '@/api/evaluation'
import Mf0EvaluationWorkbench from './Mf0EvaluationWorkbench.vue'

vi.mock('@/api/evaluation', () => ({
  fetchSelectionStudies: vi.fn(),
  fetchBlindItem: vi.fn(),
  createSelectionStudy: vi.fn(),
  saveBlindDecision: vi.fn(),
  finalizeSelectionStudy: vi.fn(),
}))

const pair = {
  id: 'pair-1',
  two_real_outputs_ready: true,
}

const study = {
  schema: 'model-factory-mf0-selection-study/v1',
  id: 'study-1',
  pair_id: pair.id,
  state: 'reviewing' as const,
  score_ready: true,
  score_receipt_sha256: 'b'.repeat(64),
  primary_required: 100,
  primary_decided: 0,
  control_required: 10,
  control_decided: 0,
  total_items: 110,
  total_decided: 0,
  next_pending_ordinal: 0,
  can_finalize: false,
  created_at: '2026-08-12T00:00:00Z',
  finalized_at: null,
  report: null,
}

describe('MF-0 evaluation workbench', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    vi.mocked(api.fetchSelectionStudies).mockResolvedValue([study])
    vi.mocked(api.fetchBlindItem).mockResolvedValue({
      schema: 'model-factory-mf0-blind-item/v1',
      study_id: study.id,
      id: 'blind-1',
      ordinal: 0,
      total_items: 110,
      source: {
        work_id: 'work-1',
        chunk_id: 'chunk-1',
        paragraphs: [{ paragraph_id: 'p1', start_cp: 0, end_cp: 5, text: '人物作出决定。' }],
      },
      a: { error_code: 'invalid-output', items: [] },
      b: { error_code: 'invalid-output', items: [] },
      decision: null,
      blind: true,
    })
  })

  it('keeps the review DOM anonymous before finalization', async () => {
    const wrapper = mount(Mf0EvaluationWorkbench, { props: { pairs: [pair] } })
    await flushPromises()
    expect(wrapper.text()).toContain('输出 A')
    expect(wrapper.text()).toContain('输出 B')
    const serialized = wrapper.html().toLowerCase()
    expect(serialized).not.toContain('qwen25')
    expect(serialized).not.toContain('qwen3')
    expect(serialized).not.toContain('candidate_id')
    expect(serialized).not.toContain('repository')
    expect(serialized).not.toContain('revision')
    expect(serialized).not.toContain('raw_content')
    expect(wrapper.text()).toContain('0/110')
    expect(wrapper.get('.finalize').attributes('disabled')).toBeDefined()
  })

  it('redacts accidental candidate identity returned in blinded content', async () => {
    vi.mocked(api.fetchBlindItem).mockResolvedValue({
      schema: 'model-factory-mf0-blind-item/v1',
      study_id: study.id,
      id: 'blind-identity',
      ordinal: 0,
      total_items: 110,
      source: {
        work_id: 'repository-qwen3',
        chunk_id: 'candidate_id-revision',
        paragraphs: [
          {
            paragraph_id: 'p1',
            start_cp: 0,
            end_cp: 5,
            text: 'Qwen2.5-7B-Instruct repository revision',
          },
        ],
      },
      a: {
        items: [
          {
            ordinal: 0,
            atom_kind: 'candidate_id',
            title: 'Qwen3 repository',
            observation: 'revision qwen25',
            model_quote: 'Qwen2.5-7B-Instruct',
            subject_mentions: [],
            binding: { state: 'resolved', paragraph_id: 'p1', start_cp: 0, end_cp: 5 },
          },
        ],
      },
      b: { error_code: 'qwen3_revision', items: [] },
      decision: null,
      blind: true,
    })
    const wrapper = mount(Mf0EvaluationWorkbench, { props: { pairs: [pair] } })
    await flushPromises()

    const serialized = wrapper.html().toLowerCase()
    expect(serialized).not.toContain('qwen25')
    expect(serialized).not.toContain('qwen3')
    expect(serialized).not.toContain('candidate_id')
    expect(serialized).not.toContain('repository')
    expect(serialized).not.toContain('revision')
  })

  it('shows only the backend selected model after a finalized report', async () => {
    vi.mocked(api.fetchSelectionStudies).mockResolvedValue([
      {
        ...study,
        state: 'finalized',
        total_decided: 110,
        primary_decided: 100,
        control_decided: 10,
        next_pending_ordinal: null,
        can_finalize: false,
        finalized_at: '2026-08-12T00:01:00Z',
        report: {
          schema: 'model-factory-mf0-base-model-selection/v1',
          state: 'finalized',
          selected_candidate_id: 'qwen25-7b-instruct',
          qwen3_replaces_baseline: false,
          decision_reason: 'fallback_gate_failed_or_insufficient',
          gate_results: [],
          score_receipt_sha256: 'b'.repeat(64),
          blind_receipt_sha256: 'c'.repeat(64),
          caveat: '只完成 MF-0。',
          root_sha256: 'd'.repeat(64),
        },
      },
    ])
    const wrapper = mount(Mf0EvaluationWorkbench, { props: { pairs: [pair] } })
    await flushPromises()
    expect(wrapper.text()).toContain('qwen25-7b-instruct')
    expect(wrapper.text()).toContain('BASELINE RETAINED')
    expect(wrapper.find('input[type="radio"]').exists()).toBe(false)
  })
})
