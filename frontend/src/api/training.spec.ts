import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  TrainingApiError,
  createTrainingExperiment,
  downloadTrainingArtifact,
  estimateTraining,
  fetchTrainingReadiness,
  fetchTrainingRemoteTaskEvents,
  fetchTrainingTemplates,
  fetchTrainingRemoteTask,
  freezeTrainingExperiment,
  runLocalGgufSmoke,
  submitTrainingPhase,
  type TrainingSpec,
} from './training'

const spec: TrainingSpec = {
  engine: 'llama_factory',
  finetuning_type: 'lora',
  quantization_bit: 4,
  template: 'qwen',
  cutoff_len: 2048,
  learning_rate: '0.0001',
  num_train_epochs: 1,
  per_device_train_batch_size: 1,
  gradient_accumulation_steps: 4,
  seed: 20260812,
  lora_rank: 8,
  lora_alpha: 16,
  lora_dropout: '0.0',
  target_modules: ['q_proj', 'v_proj'],
  warmup_ratio: '0.0',
  logging_steps: 1,
  save_steps: 10,
  save_total_limit: 2,
  bf16: true,
  fp16: false,
  gradient_checkpointing: true,
  world_size: 1,
  deepspeed: 'none',
}

function response(data: unknown, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: () => Promise.resolve(JSON.stringify(data)),
  }
}

afterEach(() => vi.unstubAllGlobals())

describe('MF-0 QLoRA training API', () => {
  it('URL-encodes readiness without exposing the retired arbitrary manifest import API', async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(response({ ok: true, data: { ready: false } }))
    vi.stubGlobal('fetch', fetchMock)

    await fetchTrainingReadiness('profile with/slash')

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      '/api/v1/mf0/qlora/readiness?profile_id=profile%20with%2Fslash',
    )
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('creates and freezes an experiment without accepting arbitrary command fields', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ ok: true, data: { id: 'experiment-1' } }))
      .mockResolvedValueOnce(response({ ok: true, data: { id: 'experiment-1', state: 'frozen' } }))
    vi.stubGlobal('fetch', fetchMock)

    await createTrainingExperiment({ dataset_id: 'dataset-1', profile_id: 'profile-1', spec })
    await freezeTrainingExperiment('experiment/one')

    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/v1/mf0/qlora/experiments')
    expect(JSON.parse(String((fetchMock.mock.calls[0]?.[1] as RequestInit).body))).toEqual({
      dataset_id: 'dataset-1',
      profile_id: 'profile-1',
      spec,
      confirmation: 'create-training-experiment',
    })
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      '/api/v1/mf0/qlora/experiments/experiment%2Fone/freeze',
    )
    expect(JSON.parse(String((fetchMock.mock.calls[1]?.[1] as RequestInit).body))).toEqual({
      confirmation: 'freeze-training-experiment',
    })
  })

  it('loads server templates and posts an estimate without inventing a cost', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        response({ ok: true, data: { schema: 'model-factory-mf5-training-template-catalog/v1', templates: [] } }),
      )
      .mockResolvedValueOnce(
        response({ ok: true, data: { schema: 'model-factory-mf5-training-estimate/v1', ready: true } }),
      )
    vi.stubGlobal('fetch', fetchMock)

    await fetchTrainingTemplates()
    await estimateTraining({
      dataset_id: 'dataset-1',
      profile_id: 'profile-1',
      spec,
      template_id: 'general',
    })

    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/v1/mf0/qlora/templates')
    expect(fetchMock.mock.calls[1]?.[0]).toBe('/api/v1/mf0/qlora/estimates')
    expect(JSON.parse(String((fetchMock.mock.calls[1]?.[1] as RequestInit).body))).toEqual({
      dataset_id: 'dataset-1',
      profile_id: 'profile-1',
      spec,
      template_id: 'general',
    })
  })

  it('loads the bounded diagnostic event projection without reconciling the task', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        ok: true,
        data: { schema: 'model-factory-mf5-training-event-projection/v1', events: [] },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    await fetchTrainingRemoteTaskEvents('task/unsafe')

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/mf0/qlora/remote-tasks/task%2Funsafe/events',
      expect.objectContaining({ headers: { Accept: 'application/json' } }),
    )
  })

  it('submits only a fixed phase and preserves the explicit checkpoint-resume reference', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ ok: true, data: { id: 'task-1' } }))
    vi.stubGlobal('fetch', fetchMock)

    await submitTrainingPhase('experiment/one', 'train_qlora', {
      execution_mode: 'automatic',
      resume_of_attempt_id: 'attempt-previous',
    })

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      '/api/v1/mf0/qlora/experiments/experiment%2Fone/phases/train_qlora/submit',
    )
    expect(JSON.parse(String((fetchMock.mock.calls[0]?.[1] as RequestInit).body))).toEqual({
      execution_mode: 'automatic',
      resume_of_attempt_id: 'attempt-previous',
      confirmation: 'submit-frozen-training-phase',
    })
  })

  it('uses the runtime task endpoint for reconciliation and artifact endpoint for verified downloads', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ ok: true, data: { id: 'task-1' } }))
      .mockResolvedValueOnce(response({ ok: true, data: { id: 'artifact-1', state: 'local_verified' } }))
    vi.stubGlobal('fetch', fetchMock)

    await fetchTrainingRemoteTask('task/one')
    await downloadTrainingArtifact('experiment/one', 'artifact/two')

    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/v1/mf0/qlora/remote-tasks/task%2Fone')
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      '/api/v1/mf0/qlora/experiments/experiment%2Fone/artifacts/artifact%2Ftwo/download',
    )
    expect(JSON.parse(String((fetchMock.mock.calls[1]?.[1] as RequestInit).body))).toEqual({
      confirmation: 'download-frozen-training-artifact',
    })
  })

  it('runs the independent Windows GGUF smoke through its fixed confirmation contract', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        ok: true,
        data: { id: 'local-smoke-1', state: 'succeeded', artifact_role: 'merged_q4_k_m' },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    await runLocalGgufSmoke('experiment/one', {
      artifact_id: 'artifact/q4',
      llama_cli_path: 'C:\\llama.cpp\\llama-cli.exe',
    })

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      '/api/v1/mf0/qlora/experiments/experiment%2Fone/local-gguf-smoke',
    )
    expect(JSON.parse(String((fetchMock.mock.calls[0]?.[1] as RequestInit).body))).toEqual({
      artifact_id: 'artifact/q4',
      llama_cli_path: 'C:\\llama.cpp\\llama-cli.exe',
      confirmation: 'run-local-gguf-smoke',
    })
  })

  it('keeps structured API error identity for unready training', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        response(
          {
            ok: false,
            error: {
              code: 'training_not_ready',
              message: 'QLoRA training is not ready',
              details: { failed_gates: ['preflight'] },
              request_id: 'training-request-1',
            },
          },
          409,
        ),
      ),
    )

    const error = await fetchTrainingReadiness('profile-1').catch((reason) => reason)
    expect(error).toBeInstanceOf(TrainingApiError)
    expect(error).toMatchObject({
      status: 409,
      code: 'training_not_ready',
      details: { failed_gates: ['preflight'] },
      requestId: 'training-request-1',
    })
  })
})
