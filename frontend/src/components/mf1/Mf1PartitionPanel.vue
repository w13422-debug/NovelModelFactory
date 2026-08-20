<script setup lang="ts">
import { computed } from 'vue'

import type { Mf1Partition, Mf1PartitionAssignment } from '@/api/partitions'
import type { Mf1SourceWorkspace } from '@/stores/sourceWorkspace'

const props = defineProps<{ workspace: Mf1SourceWorkspace }>()

const canEdit = computed(
  () => props.workspace.partitionPlan.value?.state === 'draft' && !props.workspace.busy.value,
)
const assignments = computed(() => props.workspace.partitionAssignments.value)

function partitionLabel(value: Mf1Partition): string {
  return {
    model_selection: '模型选型',
    train: '训练',
    validation: '验证',
    test: '测试',
  }[value]
}

function currentAssignment(workId: string): Mf1PartitionAssignment | undefined {
  return assignments.value.find((item) => item.work_id === workId)
}
</script>

<template>
  <section class="partition-panel" aria-label="MF-1 作品分区">
    <header>
      <div><span class="eyebrow">03 · PARTITION</span><h3>作品分区 draft / assignment / freeze</h3></div>
      <div class="plan-actions">
        <button type="button" :disabled="workspace.busy.value || !workspace.selectedProject.value || workspace.dirty.value" @click="workspace.createNewPartitionPlan">新建草案</button>
      </div>
    </header>
    <p v-if="!workspace.selectedProject.value" class="empty">选择项目后可创建作品分区计划。</p>
    <template v-else>
      <div v-if="workspace.plans.value.length" class="plan-list">
        <button v-for="plan in workspace.plans.value" :key="plan.id" type="button" :disabled="workspace.busy.value || workspace.dirty.value || plan.id === workspace.partitionPlan.value?.id" :class="{ active: plan.id === workspace.partitionPlan.value?.id }" @click="workspace.loadPartitionPlan(plan.id)">#{{ plan.generation_no }} · {{ plan.state }} · rev {{ plan.revision }}</button>
      </div>
      <p v-else class="empty">尚无分区草案。正式来源提交后可新建分区。</p>

      <template v-if="workspace.partitionPlan.value">
        <div class="plan-meta"><strong>#{{ workspace.partitionPlan.value.generation_no }} · {{ workspace.partitionPlan.value.state }}</strong><code v-if="workspace.partitionPlan.value.root_sha256">{{ workspace.partitionPlan.value.root_sha256 }}</code></div>
        <div v-if="!workspace.partitionAssignments.value.length && workspace.works.value.length" class="seed-row">
          <span>当前草案尚未分配已提交作品。</span>
          <button type="button" :disabled="!canEdit" @click="workspace.seedPartitionAssignments">载入所有作品</button>
        </div>
        <div v-if="workspace.partitionAssignments.value.length" class="assignment-list">
          <article v-for="assignment in workspace.partitionAssignments.value" :key="assignment.work_id">
            <div><strong>{{ assignment.title || currentAssignment(assignment.work_id)?.title || assignment.work_id }}</strong><small>{{ assignment.author || '作者未填' }}</small></div>
            <select :value="assignment.partition" :disabled="!canEdit" @change="workspace.setPartitionAssignment(assignment.work_id, { partition: ($event.target as HTMLSelectElement).value as Mf1Partition })"><option value="model_selection">模型选型</option><option value="train">训练</option><option value="validation">验证</option><option value="test">测试</option></select>
            <input :value="assignment.reason" maxlength="1000" placeholder="分区理由（可留空）" :disabled="!canEdit" @input="workspace.setPartitionAssignment(assignment.work_id, { reason: ($event.target as HTMLInputElement).value })" />
            <span class="partition-label">{{ partitionLabel(assignment.partition) }}</span>
          </article>
        </div>
        <div class="freeze-row">
          <span v-if="workspace.partitionPlan.value.state === 'frozen'" class="frozen-note">此计划已经冻结，不可修改。</span>
          <template v-else><span v-if="workspace.partitionDirty.value" class="dirty-note">分区有未保存修改；先保存才能冻结。</span><button type="button" class="primary" :disabled="!canEdit || !workspace.partitionAssignments.value.length" @click="workspace.saveAssignments">保存 assignments</button><button type="button" class="freeze" :disabled="!canEdit || workspace.partitionDirty.value || !workspace.partitionAssignments.value.length" @click="workspace.freezePlan">冻结计划</button></template>
        </div>
      </template>
    </template>
  </section>
</template>

<style scoped>
.partition-panel { display: grid; gap: 12px; min-width: 0; } header, .plan-actions, .freeze-row, .seed-row { display: flex; align-items: center; justify-content: space-between; gap: 9px; } h3 { margin: 3px 0 0; font-size: 17px; }.eyebrow { color: #0f766e; font-size: 11px; font-weight: 700; letter-spacing: .09em; } button, input, select { font: inherit; }button { border: 1px solid #bed0cc; background: #fff; border-radius: 6px; padding: 7px 10px; cursor: pointer; }button:disabled { opacity: .55; cursor: not-allowed; }.plan-list { display: flex; flex-wrap: wrap; gap: 6px; }.plan-list button.active { border-color: #0f766e; background: #ecfdf5; }.plan-meta { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 8px; border: 1px solid #dce7e5; background: #f8fbfa; border-radius: 7px; }.plan-meta code { color: #526c68; font-size: 11px; overflow-wrap: anywhere; }.seed-row { padding: 8px; background: #fffbeb; color: #775910; font-size: 13px; }.assignment-list { display: grid; gap: 7px; }.assignment-list article { display: grid; grid-template-columns: minmax(110px, .8fr) 112px minmax(120px, 1fr) 64px; gap: 7px; align-items: center; border-bottom: 1px solid #e6eeec; padding-bottom: 7px; }.assignment-list div { display: grid; gap: 2px; }.assignment-list small { color: #718284; font-size: 11px; }.assignment-list input, .assignment-list select { min-width: 0; width: 100%; box-sizing: border-box; border: 1px solid #cbd5d6; border-radius: 6px; padding: 7px; background: #fff; }.partition-label { color: #0f766e; font-size: 12px; }.freeze-row { border-top: 1px solid #e4ece9; padding-top: 11px; }.primary { border-color: #0f766e; background: #0f766e; color: #fff; }.freeze { color: #8a4b08; border-color: #e7b878; }.dirty-note { color: #a16207; font-size: 12px; }.frozen-note { color: #0f766e; font-size: 12px; }.empty { margin: 0; color: #657478; font-size: 13px; }@media (max-width: 720px) { .assignment-list article { grid-template-columns: 1fr 1fr; }.partition-label { display: none; } }
</style>
