import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  fetchMf0Plan,
  fetchMf0SelectionGenerations,
  fetchSystemStatus,
  prepareMf0SelectionGeneration,
} from './system'

afterEach(() => vi.unstubAllGlobals())

describe('fetchSystemStatus', () => {
  it('accepts the frozen Chinese book-atom capability contract', async () => {
    const responses = [
      {
        ok: true,
        data: {
          status: 'ok',
          product: 'Novel Agent Model Factory',
          version: '0.1.0',
          schema_version: '0001_bootstrap',
          language: 'zh-CN',
          capability: 'book_atom_extraction',
        },
      },
      { ok: true, data: { stage: 'MF-0' } },
    ]
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(() =>
        Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(responses.shift()) }),
      ),
    )
    await expect(fetchSystemStatus()).resolves.toMatchObject({
      status: 'ok',
      stage: 'MF-0',
      language: 'zh-CN',
      capability: 'book_atom_extraction',
    })
  })

  it('rejects an unexpected capability instead of presenting a false healthy state', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((path: string) =>
        Promise.resolve({
          ok: true,
          status: 200,
          json: () =>
            Promise.resolve(
              path.endsWith('/health')
                ? { ok: true, data: { status: 'ok', language: 'zh-CN', capability: 'generic' } }
                : { ok: true, data: { stage: 'MF-0' } },
            ),
        }),
      ),
    )
    await expect(fetchSystemStatus()).rejects.toThrow('能力契约不匹配')
  })

  it('rejects an HTTP-200 version error envelope', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((path: string) =>
        Promise.resolve({
          ok: true,
          status: 200,
          json: () =>
            Promise.resolve(
              path.endsWith('/health')
                ? {
                    ok: true,
                    data: {
                      status: 'ok',
                      language: 'zh-CN',
                      capability: 'book_atom_extraction',
                    },
                  }
                : { ok: false, error: { code: 'version_unavailable' } },
            ),
        }),
      ),
    )
    await expect(fetchSystemStatus()).rejects.toThrow('能力契约不匹配')
  })
})

describe('fetchMf0Plan', () => {
  it('accepts exactly two frozen Chinese book-atom candidates', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            ok: true,
            data: {
              stage: 'MF-0F',
              status: 'preparing_real_validation',
              language: 'zh-CN',
              capability: 'book_atom_extraction',
              candidates: [{ id: 'base' }, { id: 'challenger' }],
              selection_policy: {
                training_eligibility: 'never',
                raw_output_contract: 'book-atom-candidate/v1',
              },
              gold_policy: {
                record_contract: 'book-atom-candidate/v1',
                authority_kind: 'human_local',
                training_eligibility: 'never',
              },
            },
          }),
      }),
    )
    await expect(fetchMf0Plan()).resolves.toMatchObject({
      stage: 'MF-0F',
      candidates: [{ id: 'base' }, { id: 'challenger' }],
    })
  })
})

describe('MF-0 model-selection generations', () => {
  it('lists frozen never-train generations', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            ok: true,
            data: {
              generations: [
                {
                  generation_id: 'mf0-selection-001',
                  state: 'frozen',
                  partition: 'model_selection',
                  training_eligibility: 'never',
                  work_count: 5,
                  chunk_count: 200,
                  root_sha256: 'a'.repeat(64),
                  contract_status: 'current',
                  manifest_path: 'C:/data/manifest.json',
                },
              ],
            },
          }),
      }),
    )
    await expect(fetchMf0SelectionGenerations()).resolves.toHaveLength(1)
  })

  it('always sends the permanent never-train confirmation when freezing', async () => {
    const payload = {
      ok: true,
      data: {
        schema: 'model-factory-mf0-selection-validation/v1',
        status: 'pass',
        generation_id: 'mf0-selection-001',
        state: 'frozen',
        partition: 'model_selection',
        training_eligibility: 'never',
        contract_status: 'current',
        work_count: 5,
        chunk_count: 200,
        member_count: 411,
        root_sha256: 'b'.repeat(64),
        manifest_path: 'C:/data/manifest.json',
        forbidden_uses: ['train', 'validation', 'evaluation_test', 'few_shot'],
      },
    }
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      text: () => Promise.resolve(JSON.stringify(payload)),
    })
    vi.stubGlobal('fetch', fetchMock)
    const sources = Array.from({ length: 5 }, (_, index) => ({
      path: `C:/books/${index}.txt`,
      title: `作品${index}`,
      author: '',
    }))
    await expect(
      prepareMf0SelectionGeneration({ sources, target_chunks: 200 }),
    ).resolves.toMatchObject({ status: 'pass', training_eligibility: 'never' })
    const request = fetchMock.mock.calls[0][1] as RequestInit
    expect(JSON.parse(String(request.body))).toMatchObject({
      confirmation: 'permanent-never-train',
      target_chunks: 200,
    })
  })

  it('reports a non-JSON server failure as an actionable HTTP error', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 500,
        text: () => Promise.resolve('Internal Server Error'),
      }),
    )
    await expect(
      prepareMf0SelectionGeneration({ sources: [], target_chunks: 200 }),
    ).rejects.toThrow('本地服务返回 HTTP 500')
  })
})
