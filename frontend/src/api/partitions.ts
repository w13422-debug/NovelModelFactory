import { mf1Request } from './projects'

export type Mf1Partition = 'model_selection' | 'train' | 'validation' | 'test'

export interface Mf1PartitionAssignment {
  work_id: string
  partition: Mf1Partition
  reason: string
  title?: string
  author?: string
  identity_key?: string
}

export interface Mf1PartitionPlan {
  id: string
  project_id: string
  generation_no: number
  state: 'draft' | 'frozen'
  revision: number
  assignments: Mf1PartitionAssignment[]
  manifest_relpath?: string | null
  manifest_sha256?: string | null
  root_sha256?: string | null
  frozen_at?: string | null
  created_at?: string
}

function plansPath(projectId: string): string {
  return '/api/v1/projects/' + encodeURIComponent(projectId) + '/partition-plans'
}

function unwrap<T>(data: { plan: T } | { plans: T[] } | T): T {
  return typeof data === 'object' && data !== null && 'plan' in data ? data.plan : data as T
}

export function createPartitionPlan(projectId: string): Promise<Mf1PartitionPlan> {
  return mf1Request<{ plan: Mf1PartitionPlan }>(plansPath(projectId), { method: 'POST' }).then(unwrap)
}

export function fetchPartitionPlans(projectId: string): Promise<Mf1PartitionPlan[]> {
  return mf1Request<{ plans: Mf1PartitionPlan[] }>(plansPath(projectId)).then((data) => data.plans)
}

export function fetchPartitionPlan(planId: string): Promise<Mf1PartitionPlan> {
  return mf1Request<{ plan: Mf1PartitionPlan }>(
    '/api/v1/partition-plans/' + encodeURIComponent(planId),
  ).then(unwrap)
}

export function savePartitionAssignments(
  planId: string,
  expectedRevision: number,
  assignments: Mf1PartitionAssignment[],
): Promise<Mf1PartitionPlan> {
  return mf1Request<{ plan: Mf1PartitionPlan }>(
    '/api/v1/partition-plans/' + encodeURIComponent(planId) + '/assignments',
    { method: 'PUT', body: JSON.stringify({ expected_revision: expectedRevision, assignments }) },
  ).then(unwrap)
}

export function freezePartitionPlan(
  planId: string,
  expectedRevision: number,
): Promise<Mf1PartitionPlan> {
  return mf1Request<{ plan: Mf1PartitionPlan }>(
    '/api/v1/partition-plans/' + encodeURIComponent(planId) + '/freeze',
    {
      method: 'POST',
      body: JSON.stringify({
        expected_revision: expectedRevision,
        confirmation: 'freeze-work-partition-plan',
      }),
    },
  ).then(unwrap)
}
