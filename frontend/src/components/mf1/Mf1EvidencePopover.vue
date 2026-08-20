<script setup lang="ts">
import { computed } from 'vue'

import type { Mf1EvidenceAnchor } from '@/api/candidates'

const props = defineProps<{
  evidence?: Mf1EvidenceAnchor[]
  triggerText?: string
}>()

const emit = defineEmits<{ 'open-evidence': [anchor: Mf1EvidenceAnchor] }>()
const anchors = computed(() => props.evidence ?? [])
</script>

<template>
  <n-popover trigger="click" placement="right" :width="360" :disabled="!anchors.length">
    <template #trigger>
      <n-button size="tiny" tertiary :disabled="!anchors.length">
        {{ triggerText ?? `证据 ${anchors.length} 条` }}
      </n-button>
    </template>
    <div class="evidence-list" aria-label="候选原文证据">
      <article v-for="(anchor, index) in anchors" :key="`${anchor.paragraph_id}-${anchor.char_start}-${index}`">
        <small>文档 {{ anchor.document_id }} · 字符 [{{ anchor.char_start }}, {{ anchor.char_end }})</small>
        <blockquote>「{{ anchor.source_quote }}」</blockquote>
        <n-button size="tiny" type="primary" ghost @click="emit('open-evidence', anchor)">
          查看原文并高亮
        </n-button>
      </article>
    </div>
  </n-popover>
</template>

<style scoped>
.evidence-list { display: grid; gap: 12px; max-height: 320px; overflow: auto; }
article { display: grid; gap: 6px; }
article + article { border-top: 1px solid #dce7e5; padding-top: 12px; }
small { color: #657478; font-size: 12px; overflow-wrap: anywhere; }
blockquote { margin: 0; border-left: 3px solid #0f766e; border-radius: 4px; padding: 7px 10px; background: #ecfdf5; color: #263c36; font-family: Georgia, 'Songti SC', serif; font-size: 13px; line-height: 1.65; }
</style>
