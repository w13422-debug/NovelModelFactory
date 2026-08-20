<script setup lang="ts">
import { onMounted, ref } from 'vue'

import type { Mf1EvidenceAnchor } from '@/api/candidates'
import Mf1PartitionPanel from '@/components/mf1/Mf1PartitionPanel.vue'
import Mf1CandidatePanel from '@/components/mf1/Mf1CandidatePanel.vue'
import Mf1ProjectPanel from '@/components/mf1/Mf1ProjectPanel.vue'
import Mf1SourcePanel from '@/components/mf1/Mf1SourcePanel.vue'
import Mf3TeacherWorkbench from '@/components/Mf3TeacherWorkbench.vue'
import { createMf1SourceWorkspace } from '@/stores/sourceWorkspace'

const workspace = createMf1SourceWorkspace()
const candidateBusy = ref(false)
const candidateDirty = ref(false)
const requestedCandidateId = ref('')
const teacherWorkbench = ref<InstanceType<typeof Mf3TeacherWorkbench> | null>(null)
const viewSwitchNotice = ref('')

function flushBeforeClose(): boolean {
  return !workspace.busy.value
    && !workspace.dirty.value
    && !candidateBusy.value
    && !candidateDirty.value
    && (teacherWorkbench.value?.flushBeforeClose() ?? true)
}

function openEvidence(anchor: Mf1EvidenceAnchor) {
  void workspace.openEvidence(anchor)
}

function openCandidate(candidateId: string) {
  requestedCandidateId.value = candidateId
  switchView('candidates')
}

function switchView(next: 'source' | 'candidates' | 'teachers') {
  if (next === workspace.activeView.value) return
  if (workspace.activeView.value === 'teachers' && !(teacherWorkbench.value?.flushBeforeClose() ?? true)) {
    viewSwitchNotice.value = '请先保存或撤销多教师蒸馏中的修改，或等待当前操作完成。'
    return
  }
  if (workspace.activeView.value === 'candidates' && (candidateBusy.value || candidateDirty.value)) {
    viewSwitchNotice.value = '请先保存或撤销候选审核中的修改，或等待当前操作完成。'
    return
  }
  viewSwitchNotice.value = ''
  workspace.activeView.value = next
}

function selectProject(projectId: string) {
  if (workspace.activeView.value === 'teachers' && !(teacherWorkbench.value?.flushBeforeClose() ?? true)) {
    viewSwitchNotice.value = '请先保存或撤销多教师蒸馏中的修改，或等待当前操作完成。'
    return
  }
  if (workspace.activeView.value === 'candidates' && (candidateBusy.value || candidateDirty.value)) {
    viewSwitchNotice.value = '请先保存或撤销候选审核中的修改，或等待当前操作完成。'
    return
  }
  viewSwitchNotice.value = ''
  void workspace.selectProject(projectId)
}

defineExpose({ flushBeforeClose, openEvidence })

onMounted(() => {
  void workspace.refreshProjects()
})
</script>

<template>
  <section class="mf1-workspace" aria-label="MF-1 来源、分区与候选审核工作台">
    <header class="workspace-heading">
      <div><span>MF-1 · SOURCE &amp; ATOM WORKSPACE</span><h2>中文小说来源、原子候选审核与双链回查</h2></div>
      <strong :data-busy="workspace.busy.value || candidateBusy">{{ workspace.busy.value || candidateBusy ? '处理中' : workspace.dirty.value || candidateDirty ? '有待处理修改' : '可安全切换' }}</strong>
    </header>
    <p class="scope">先建立项目，再预检 TXT / EPUB；只有提交后才成为正式来源。分区计划以 revision 保存，冻结后不可改写。</p>
    <p v-if="workspace.error.value" class="error-banner" role="alert">{{ workspace.error.value }}</p>
    <p v-if="workspace.notice.value" class="notice-banner" role="status">{{ workspace.notice.value }}</p>
    <p v-if="viewSwitchNotice" class="notice-banner" role="status">{{ viewSwitchNotice }}</p>
    <nav class="workspace-tabs" aria-label="MF-1 工作区视图">
      <button type="button" :class="{ active: workspace.activeView.value === 'source' }" @click="switchView('source')">来源与分区</button>
      <button type="button" :class="{ active: workspace.activeView.value === 'candidates' }" :disabled="!workspace.selectedProjectId.value" @click="switchView('candidates')">原子候选审核</button>
      <button type="button" :class="{ active: workspace.activeView.value === 'teachers' }" @click="switchView('teachers')">多教师蒸馏</button>
    </nav>
    <div class="workspace-grid">
      <aside><Mf1ProjectPanel :projects="workspace.projects.value" :selected-project-id="workspace.selectedProjectId.value" :busy="workspace.busy.value" :locked="workspace.dirty.value" @create="workspace.createNewProject" @select="selectProject" @refresh="workspace.refreshProjects" /></aside>
      <main>
        <Mf1SourcePanel v-if="workspace.activeView.value === 'source'" :workspace="workspace" @set-error="workspace.error.value = $event" @set-evidence-paragraph-id="workspace.evidenceParagraphId.value = $event" @open-candidate="openCandidate" />
        <Mf1CandidatePanel v-else-if="workspace.activeView.value === 'candidates'" :project-id="workspace.selectedProjectId.value" :works="workspace.works.value" :source-tree="workspace.sourceTree.value" :requested-candidate-id="requestedCandidateId" @open-evidence="openEvidence" @load-document="workspace.loadSourceEvidence" @busy-change="candidateBusy = $event" @dirty-change="candidateDirty = $event" />
        <Mf3TeacherWorkbench v-else ref="teacherWorkbench" :project-id="workspace.selectedProjectId.value" @open-candidate="openCandidate" />
      </main>
    </div>
    <Mf1PartitionPanel v-if="workspace.activeView.value === 'source'" :workspace="workspace" />
  </section>
</template>

<style scoped>
.mf1-workspace { display: grid; gap: 16px; margin-top: 24px; padding: 18px; border: 1px solid #cfe1dc; border-radius: 10px; background: #fff; color: #253639; }.workspace-heading { display: flex; justify-content: space-between; align-items: start; gap: 16px; }.workspace-heading span { color: #0f766e; font-size: 11px; font-weight: 700; letter-spacing: .1em; }.workspace-heading h2 { margin: 4px 0 0; font-size: 21px; }.workspace-heading strong { color: #657478; white-space: nowrap; font-size: 12px; }.workspace-heading strong[data-busy="true"] { color: #a16207; }.scope { margin: -7px 0 0; color: #617074; line-height: 1.55; font-size: 13px; }.workspace-grid { display: grid; grid-template-columns: minmax(220px, .32fr) minmax(0, 1fr); gap: 18px; border-top: 1px solid #dfebe7; padding-top: 16px; }.workspace-grid aside { padding-right: 17px; border-right: 1px solid #e2ece9; }.error-banner, .notice-banner { margin: 0; border-radius: 7px; padding: 9px 11px; font-size: 13px; }.error-banner { border: 1px solid #fecaca; background: #fef2f2; color: #991b1b; }.notice-banner { border: 1px solid #bfe5d8; background: #f0fdf8; color: #166534; }@media (max-width: 820px) { .workspace-grid { grid-template-columns: 1fr; }.workspace-grid aside { padding: 0 0 14px; border-right: 0; border-bottom: 1px solid #e2ece9; }.workspace-heading { display: grid; }.workspace-heading strong { white-space: normal; } }
.workspace-tabs { display: flex; gap: 8px; }.workspace-tabs button { border: 1px solid #bed0cc; border-radius: 999px; padding: 7px 13px; background: #fff; color: #405457; cursor: pointer; }.workspace-tabs button.active { border-color: #0f766e; background: #ecfdf5; color: #0f5f59; font-weight: 700; }.workspace-tabs button:disabled { opacity: .5; cursor: not-allowed; }
</style>
