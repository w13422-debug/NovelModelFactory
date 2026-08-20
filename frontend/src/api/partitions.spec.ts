import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createPartitionPlan, fetchPartitionPlan, fetchPartitionPlans, freezePartitionPlan, savePartitionAssignments } from './partitions'

function response(data: unknown) {
  return new Response(JSON.stringify({ ok: true, data }), {
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('MF-1 partition API', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('creates, saves, and freezes plans with revisions', async () => {
    const plan = { id: 'plan-1', project_id: 'p1', generation_no: 1, state: 'draft', revision: 1, assignments: [] }
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response({ plan }))
      .mockResolvedValueOnce(response({ plans: [plan] }))
      .mockResolvedValueOnce(response({ plan }))
      .mockResolvedValueOnce(response({ plan: { ...plan, revision: 2 } }))
      .mockResolvedValueOnce(response({ plan: { ...plan, state: 'frozen', revision: 3 } }))

    await createPartitionPlan('p 1')
    await fetchPartitionPlans('p 1')
    await fetchPartitionPlan('plan 1')
    await savePartitionAssignments('plan 1', 1, [{ work_id: 'w1', partition: 'train', reason: '主训练' }])
    await freezePartitionPlan('plan 1', 2)

    expect(fetchMock.mock.calls.map(([path, init]) => [
      path, (init as RequestInit | undefined)?.method ?? 'GET',
    ])).toEqual([
      ['/api/v1/projects/p%201/partition-plans', 'POST'],
      ['/api/v1/projects/p%201/partition-plans', 'GET'],
      ['/api/v1/partition-plans/plan%201', 'GET'],
      ['/api/v1/partition-plans/plan%201/assignments', 'PUT'],
      ['/api/v1/partition-plans/plan%201/freeze', 'POST'],
    ])
    expect(JSON.parse((fetchMock.mock.calls[4][1] as RequestInit).body as string)).toMatchObject({
      expected_revision: 2, confirmation: 'freeze-work-partition-plan',
    })
  })
})
