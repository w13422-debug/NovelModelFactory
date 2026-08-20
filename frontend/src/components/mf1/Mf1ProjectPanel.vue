<script setup lang="ts">
import { ref } from 'vue'

import type { Mf1Project } from '@/api/projects'

const props = defineProps<{
  projects: Mf1Project[]
  selectedProjectId: string
  busy: boolean
  locked: boolean
}>()

const emit = defineEmits<{
  create: [name: string]
  select: [projectId: string]
  refresh: []
}>()

const projectName = ref('')

function submitProject() {
  const name = projectName.value.trim()
  if (!name || props.busy || props.locked) return
  emit('create', name)
  projectName.value = ''
}
</script>

<template>
  <section class="project-panel" aria-label="MF-1 项目">
    <header>
      <div>
        <span class="eyebrow">01 · PROJECT</span>
        <h3>项目与来源范围</h3>
      </div>
      <button type="button" class="text-button" :disabled="busy || locked" @click="emit('refresh')">刷新</button>
    </header>

    <label>
      <span>新项目名称</span>
      <div class="project-create">
        <input v-model="projectName" maxlength="160" placeholder="例如：长篇小说来源集" :disabled="busy || locked" @keydown.enter.prevent="submitProject" />
        <button type="button" class="primary" :disabled="busy || locked || !projectName.trim()" @click="submitProject">新建</button>
      </div>
    </label>

    <p v-if="locked" class="lock-note">请先提交/丢弃来源预检，或保存分区修改后再切换项目。</p>
    <div v-if="projects.length" class="project-list">
      <button
        v-for="project in projects"
        :key="project.id"
        type="button"
        class="project-item"
        :class="{ selected: project.id === selectedProjectId }"
        :disabled="busy || locked || project.id === selectedProjectId"
        @click="emit('select', project.id)"
      >
        <strong>{{ project.name }}</strong>
        <small>{{ project.mode }} · revision {{ project.revision }}</small>
      </button>
    </div>
    <p v-else class="empty">尚无项目。创建项目后，才能导入中文小说来源。</p>
  </section>
</template>

<style scoped>
.project-panel { display: grid; gap: 13px; }
header, .project-create { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
h3 { margin: 3px 0 0; font-size: 17px; }
.eyebrow { color: #0f766e; font-size: 11px; font-weight: 700; letter-spacing: .09em; }
label { display: grid; gap: 6px; color: #3d4b50; font-size: 13px; }
input { min-width: 0; width: 100%; box-sizing: border-box; border: 1px solid #cbd5d6; border-radius: 6px; padding: 8px 9px; font: inherit; }
button { font: inherit; cursor: pointer; }
button:disabled { cursor: not-allowed; opacity: .55; }
.primary { border: 0; border-radius: 6px; background: #0f766e; color: #fff; padding: 8px 12px; white-space: nowrap; }
.text-button { border: 0; color: #0f766e; background: transparent; padding: 4px; }
.project-list { display: grid; max-height: 220px; overflow: auto; gap: 7px; }
.project-item { display: grid; gap: 3px; text-align: left; border: 1px solid #dce7e5; border-radius: 7px; padding: 9px; background: #fff; }
.project-item.selected { border-color: #0f766e; background: #ecfdf5; }
small, .empty, .lock-note { color: #657478; font-size: 12px; line-height: 1.45; }
.lock-note { margin: 0; color: #a16207; }
.empty { margin: 0; }
</style>
