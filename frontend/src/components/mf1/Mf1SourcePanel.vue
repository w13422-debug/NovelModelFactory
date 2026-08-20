<script setup lang="ts">
import { computed } from 'vue'

import type { Mf1SourceDocument, Mf1SourceWork } from '@/api/projects'
import type { Mf1SourceParagraph } from '@/api/sources'
import { codePointOffsetToUtf16 } from '@/lib/unicodeOffsets'
import type { Mf1SourceWorkspace } from '@/stores/sourceWorkspace'

const props = defineProps<{ workspace: Mf1SourceWorkspace }>()

const emit = defineEmits<{
  setError: [message: string]
  setEvidenceParagraphId: [value: string]
  openCandidate: [candidateId: string]
}>()

interface EvidenceDocument extends Mf1SourceDocument {
  id: string
}

function documentsForWork(work: Mf1SourceWork): EvidenceDocument[] {
  const projected = (work.documents ?? [])
    .map((document) => ({ ...document, id: document.id ?? document.document_id ?? '' }))
    .filter((document): document is EvidenceDocument => Boolean(document.id))
  if (projected.length) return projected
  if (!work.document_id) return []
  return [{
    id: work.document_id,
    source_format: work.source_format,
    canonical_sha256: work.canonical_sha256,
  }]
}

const selectedWork = computed(() =>
  props.workspace.works.value.find((work) =>
    documentsForWork(work).some((document) => document.id === props.workspace.selectedDocumentId.value),
  ) ?? null,
)

const visibleNodes = computed(() => props.workspace.sourceTree.value?.nodes ?? [])
const visibleIssues = computed(
  () => props.workspace.sourceTree.value?.issues ?? props.workspace.sourceImport.value?.issues ?? [],
)

function filename(path: string): string {
  return path.split(/[\\/]/).pop() ?? path
}

function titleFromPath(path: string): string {
  return filename(path).replace(/\.(txt|epub)$/i, '')
}

function formatFromPath(path: string): 'txt' | 'epub' {
  return /\.epub$/i.test(path) ? 'epub' : 'txt'
}

function supportedSourcePath(path: string): boolean {
  return /\.(txt|epub)$/i.test(path)
}

function documentLabel(document: EvidenceDocument, index: number): string {
  return document.title?.trim() || `文档 ${index + 1} · ${(document.source_format ?? 'unknown').toUpperCase()}`
}

function evidenceParts(paragraph: Mf1SourceParagraph): { before: string; quote: string; after: string } {
  const anchor = props.workspace.evidenceHighlight.value
  if (!anchor || anchor.paragraph_id !== paragraph.id) {
    return { before: paragraph.text, quote: '', after: '' }
  }
  const localStart = anchor.char_start - paragraph.char_start
  const localEnd = anchor.char_end - paragraph.char_start
  try {
    const utf16Start = codePointOffsetToUtf16(paragraph.text, localStart)
    const utf16End = codePointOffsetToUtf16(paragraph.text, localEnd)
    return {
      before: paragraph.text.slice(0, utf16Start),
      quote: paragraph.text.slice(utf16Start, utf16End),
      after: paragraph.text.slice(utf16End),
    }
  } catch {
    return { before: paragraph.text, quote: '', after: '' }
  }
}

async function pickSource() {
  if (props.workspace.busy.value) return
  const picker = window.pywebview?.api?.select_source_files
  if (!picker) {
    emit('setError', '当前不是桌面运行环境，无法打开本机文件选择器。请手工填写 TXT / EPUB 完整路径。')
    return
  }
  try {
    const paths = await picker()
    const path = paths.find(supportedSourcePath)
    if (!path) {
      emit('setError', '只支持 TXT 或 EPUB 来源文件。')
      return
    }
    props.workspace.setSourceDraft({
      path,
      title: props.workspace.sourceDraft.title || titleFromPath(path),
      source_format: formatFromPath(path),
    })
  } catch (reason) {
    emit('setError', reason instanceof Error ? reason.message : '无法选择本地来源文件。')
  }
}

async function commit() {
  await props.workspace.commitPreflight()
}

async function discard() {
  await props.workspace.discardPreflight()
}
</script>

<template>
  <section class="source-panel" aria-label="MF-1 来源工作台">
    <header>
      <div>
        <span class="eyebrow">02 · SOURCE IMPORT</span>
        <h3>预检、结构确认与段落证据</h3>
      </div>
      <span v-if="workspace.sourceImport.value" class="session-state">{{ workspace.sourceImport.value.state }}</span>
    </header>

    <p v-if="!workspace.selectedProject.value" class="empty">先在左侧选择或创建一个项目。</p>
    <template v-else>
      <div class="source-form">
        <label class="wide">
          <span>TXT / EPUB 本地路径</span>
          <div class="path-input">
            <input
              :value="workspace.sourceDraft.path"
              placeholder="C:\\novels\\example.txt"
              :disabled="workspace.busy.value || workspace.hasOpenSourceSession.value"
              @input="workspace.setSourceDraft({ path: ($event.target as HTMLInputElement).value })"
            />
            <button type="button" :disabled="workspace.busy.value || workspace.hasOpenSourceSession.value" @click="pickSource">选择文件</button>
          </div>
        </label>
        <label>
          <span>作品名</span>
          <input :value="workspace.sourceDraft.title" maxlength="300" :disabled="workspace.busy.value || workspace.hasOpenSourceSession.value" @input="workspace.setSourceDraft({ title: ($event.target as HTMLInputElement).value })" />
        </label>
        <label>
          <span>作者（可留空）</span>
          <input :value="workspace.sourceDraft.author" maxlength="200" :disabled="workspace.busy.value || workspace.hasOpenSourceSession.value" @input="workspace.setSourceDraft({ author: ($event.target as HTMLInputElement).value })" />
        </label>
        <label>
          <span>格式</span>
          <select :value="workspace.sourceDraft.source_format" :disabled="workspace.busy.value || workspace.hasOpenSourceSession.value" @change="workspace.setSourceDraft({ source_format: ($event.target as HTMLSelectElement).value as 'txt' | 'epub' })">
            <option value="txt">TXT</option>
            <option value="epub">EPUB</option>
          </select>
        </label>
      </div>

      <div class="source-actions">
        <button type="button" class="primary" :disabled="workspace.busy.value || !workspace.sourceDraft.path.trim() || workspace.hasOpenSourceSession.value" @click="workspace.preflightSource">运行预检</button>
        <template v-if="workspace.sourceImport.value?.state === 'preflight'">
          <button type="button" :disabled="workspace.busy.value" @click="workspace.refreshPreflightTree">刷新预检树</button>
          <button type="button" class="primary" :disabled="!workspace.canCommitPreflight.value" @click="commit">提交来源</button>
          <button type="button" class="danger" :disabled="workspace.busy.value" @click="discard">丢弃预检</button>
        </template>
      </div>

      <div v-if="workspace.sourceImport.value" class="receipt">
        <strong>预检会话：{{ workspace.sourceImport.value.title || workspace.sourceDraft.title }}</strong>
        <code>{{ workspace.sourceImport.value.id }} · {{ workspace.sourceImport.value.request_key }}</code>
      </div>

      <div v-if="visibleIssues.length" class="issue-list" aria-label="预检问题">
        <article v-for="issue in visibleIssues" :key="issue.id" :data-severity="issue.severity">
          <div><strong>{{ issue.severity.toUpperCase() }} · {{ issue.code }}</strong><p>{{ issue.message }}</p></div>
          <div class="issue-actions">
            <span v-if="issue.decision && issue.decision !== 'open'">已{{ issue.decision === 'accepted' ? '接受' : '忽略' }}</span>
            <template v-else>
              <button type="button" :disabled="workspace.busy.value || !workspace.sourceImport.value" @click="workspace.decideIssue(issue.id, 'accepted', workspace.sourceImport.value?.revision ?? 0)">接受</button>
              <button type="button" :disabled="workspace.busy.value || !workspace.sourceImport.value" @click="workspace.decideIssue(issue.id, 'dismissed', workspace.sourceImport.value?.revision ?? 0)">忽略</button>
            </template>
          </div>
        </article>
      </div>

      <div v-if="visibleNodes.length" class="node-list" aria-label="来源结构树">
        <h4>{{ workspace.sourceImport.value?.state === 'preflight' ? '预检结构树' : '正式来源树' }}</h4>
        <article v-for="node in visibleNodes" :key="node.id" class="node-row">
          <span>{{ node.kind === 'volume' ? '卷' : '章' }} {{ node.ordinal }}</span>
          <input :value="node.title" :disabled="workspace.busy.value || workspace.sourceImport.value?.state !== 'preflight'" @change="workspace.saveNode(node.id, { title: ($event.target as HTMLInputElement).value }, workspace.sourceImport.value?.revision ?? 0)" />
          <select :value="node.confidence" :disabled="workspace.busy.value || workspace.sourceImport.value?.state !== 'preflight'" @change="workspace.saveNode(node.id, { confidence: ($event.target as HTMLSelectElement).value as 'confirmed' | 'uncertain' }, workspace.sourceImport.value?.revision ?? 0)"><option value="confirmed">确认</option><option value="uncertain">待确认</option></select>
        </article>
      </div>

      <div class="evidence">
        <div class="evidence-head"><h4>正式来源回查</h4><span v-if="selectedWork">{{ selectedWork.title }}</span></div>
        <div class="work-list" v-if="workspace.works.value.length">
          <article v-for="work in workspace.works.value" :key="work.id" class="work-entry">
            <div class="work-heading"><strong>{{ work.title }}</strong><small>{{ work.author || '作者未填' }}</small></div>
            <div v-if="documentsForWork(work).length" class="document-list">
              <button
                v-for="(document, index) in documentsForWork(work)"
                :key="document.id"
                type="button"
                :class="{ active: document.id === workspace.selectedDocumentId.value }"
                :disabled="workspace.busy.value"
                :title="`读取 ${work.title} 的 ${documentLabel(document, index)} 正式来源树和已验证段落`"
                @click="workspace.loadSourceEvidence(document.id)"
              >{{ documentLabel(document, index) }}<small>{{ document.canonical_sha256?.slice(0, 12) || document.id }}</small></button>
            </div>
            <small v-else class="no-document">该作品尚未有可回查的正式文档。</small>
          </article>
        </div>
        <p v-else class="empty">提交来源后会在此显示可回查的正式作品。</p>
        <ol v-if="workspace.sourceParagraphs.value.length" class="paragraphs">
          <li v-for="paragraph in workspace.sourceParagraphs.value" :key="paragraph.id" :data-paragraph-id="paragraph.id">
            <button
              type="button"
              :class="{ active: workspace.evidenceParagraph.value?.id === paragraph.id }"
              :disabled="workspace.busy.value"
              :title="`回查正式段落 ${paragraph.id}`"
              @click="workspace.loadParagraphEvidence(paragraph.id)"
            ><span class="paragraph-ordinal">#{{ paragraph.ordinal }}</span>{{ evidenceParts(paragraph).before }}<mark v-if="evidenceParts(paragraph).quote">{{ evidenceParts(paragraph).quote }}</mark>{{ evidenceParts(paragraph).after }}</button>
          </li>
        </ol>
        <article v-if="workspace.evidenceParagraph.value" class="evidence-preview" :data-paragraph-id="workspace.evidenceParagraph.value.id" aria-label="已选段落证据">
          <strong>已选段落 #{{ workspace.evidenceParagraph.value.ordinal }}</strong>
          <code>{{ workspace.evidenceParagraph.value.id }}</code>
          <p>{{ evidenceParts(workspace.evidenceParagraph.value).before }}<mark v-if="evidenceParts(workspace.evidenceParagraph.value).quote">{{ evidenceParts(workspace.evidenceParagraph.value).quote }}</mark>{{ evidenceParts(workspace.evidenceParagraph.value).after }}</p>
          <section class="candidate-backlinks" aria-label="引用本段的原子候选">
            <header>
              <strong>引用本段的原子候选</strong>
              <label><input type="checkbox" :checked="workspace.includeCandidateHistory.value" :disabled="workspace.busy.value" @change="workspace.setCandidateHistory(($event.target as HTMLInputElement).checked)" />显示历史 revision</label>
            </header>
            <button v-for="link in workspace.paragraphCandidateLinks.value" :key="`${link.candidate.id}:${link.binding.binding_ordinal ?? 0}`" type="button" :disabled="workspace.busy.value" @click="emit('openCandidate', link.candidate.id)">
              <span>{{ link.candidate.title || link.candidate.id }}</span>
              <small>rev {{ link.candidate.revision_no }} · {{ link.candidate.is_current ? '当前' : '历史' }} · {{ link.candidate.binding_status }} · {{ link.candidate.review_state }}</small>
            </button>
            <small v-if="!workspace.paragraphCandidateLinks.value.length">当前没有候选引用这个正式段落。</small>
          </section>
        </article>
        <details class="paragraph-lookup">
          <summary>高级：按正式段落 ID 回查</summary>
          <div>
            <input :value="workspace.evidenceParagraphId.value" placeholder="正式段落 ID（source-paragraphs/{id}）" :disabled="workspace.busy.value" @input="emit('setEvidenceParagraphId', ($event.target as HTMLInputElement).value)" @keydown.enter.prevent="workspace.loadParagraphEvidence()" />
            <button type="button" :disabled="workspace.busy.value || !workspace.evidenceParagraphId.value.trim()" @click="workspace.loadParagraphEvidence()">查看段落证据</button>
          </div>
        </details>
      </div>
    </template>
  </section>
</template>

<style scoped>
.source-panel { display: grid; gap: 14px; min-width: 0; }
  header, .source-actions, .path-input, .evidence-head { display: flex; align-items: center; justify-content: space-between; gap: 9px; }
h3 { margin: 3px 0 0; font-size: 17px; } h4 { margin: 0; font-size: 14px; }
.eyebrow { color: #0f766e; font-size: 11px; font-weight: 700; letter-spacing: .09em; }
.session-state { color: #0f766e; background: #ecfdf5; border-radius: 999px; padding: 3px 8px; font-size: 12px; }
.source-form { display: grid; grid-template-columns: 1fr 1fr 110px; gap: 10px; }
.wide { grid-column: 1 / -1; } label { display: grid; gap: 5px; color: #3d4b50; font-size: 12px; }
input, select { min-width: 0; box-sizing: border-box; width: 100%; border: 1px solid #cbd5d6; border-radius: 6px; padding: 8px 9px; font: inherit; background: #fff; }
button { border: 1px solid #bed0cc; background: #fff; border-radius: 6px; padding: 7px 10px; font: inherit; cursor: pointer; }
button:disabled { opacity: .55; cursor: not-allowed; }.primary { border-color: #0f766e; background: #0f766e; color: #fff; }.danger { color: #b42318; border-color: #fecaca; }.receipt { display: grid; gap: 4px; padding: 9px; border: 1px solid #cce7df; background: #f0fdf8; border-radius: 7px; }.receipt code { overflow-wrap: anywhere; color: #52706a; font-size: 11px; }
  .issue-list, .node-list, .evidence { display: grid; gap: 7px; border-top: 1px solid #e4ece9; padding-top: 11px; }.issue-list article { display: flex; justify-content: space-between; gap: 10px; padding: 8px; border-left: 3px solid #f59e0b; background: #fffbeb; }.issue-list article[data-severity="block"] { border-color: #dc2626; background: #fef2f2; }.issue-list p { margin: 3px 0 0; color: #58676b; font-size: 12px; }.issue-actions { display: flex; align-items: center; gap: 5px; white-space: nowrap; font-size: 12px; }.node-row { display: grid; grid-template-columns: 70px minmax(130px, 1fr) 82px; gap: 7px; align-items: center; font-size: 12px; }.work-list { display: grid; gap: 8px; }.work-entry { display: grid; gap: 6px; border: 1px solid #dce7e5; border-radius: 7px; padding: 8px; }.work-heading { display: grid; gap: 2px; }.work-list button { display: grid; gap: 2px; text-align: left; }.document-list { display: flex; flex-wrap: wrap; gap: 6px; }.work-list button.active { border-color: #0f766e; background: #ecfdf5; }.work-list small { color: #6b7d81; }.no-document { color: #9a6700; }.paragraph-lookup { color: #657478; font-size: 12px; }.paragraph-lookup summary { cursor: pointer; }.paragraph-lookup div { display: flex; gap: 7px; margin-top: 7px; }.paragraph-lookup input { min-width: 0; }.paragraphs { display: grid; gap: 7px; max-height: 330px; overflow: auto; margin: 0; padding: 0; list-style: none; }.paragraphs li { border-left: 2px solid #d9e5e2; }.paragraphs li button { display: block; width: 100%; border: 0; border-radius: 0; padding: 3px 8px; text-align: left; white-space: pre-wrap; line-height: 1.65; color: #26383c; background: transparent; }.paragraphs li button:hover, .paragraphs li button.active { background: #ecfdf5; }.paragraphs .paragraph-ordinal { display: inline-block; min-width: 44px; color: #718284; font: 11px ui-monospace, monospace; }.paragraphs mark, .evidence-preview mark { border-radius: 3px; padding: 1px 2px; background: #fde68a; color: #713f12; }.evidence-preview { display: grid; gap: 4px; border: 1px solid #cce7df; border-radius: 7px; padding: 9px; background: #f0fdf8; }.evidence-preview code { color: #52706a; font-size: 11px; overflow-wrap: anywhere; }.evidence-preview p { margin: 0; white-space: pre-wrap; line-height: 1.6; }.empty { margin: 0; color: #657478; font-size: 13px; }
  .candidate-backlinks { display: grid; gap: 6px; margin-top: 5px; border-top: 1px solid #cce7df; padding-top: 8px; }.candidate-backlinks header label { display: flex; grid-auto-flow: column; align-items: center; gap: 5px; }.candidate-backlinks header input { width: auto; }.candidate-backlinks button { display: grid; gap: 2px; text-align: left; }.candidate-backlinks small { color: #657478; }
@media (max-width: 720px) { .source-form { grid-template-columns: 1fr; }.wide { grid-column: auto; }.node-row { grid-template-columns: 1fr 1fr; }.path-input { align-items: stretch; flex-direction: column; } }
</style>
