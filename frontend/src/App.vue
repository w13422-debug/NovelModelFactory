<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { zhCN } from 'naive-ui'
import {
  fetchMf0Plan,
  fetchMf0SelectionGenerations,
  fetchSystemStatus,
  prepareMf0SelectionGeneration,
  type Mf0Plan,
  type Mf0SelectionGeneration,
  type Mf0SelectionPreparationResult,
  type Mf0SelectionSourceInput,
  type SystemStatus,
} from '@/api/system'
import { themeOverrides } from '@/theme'
import Mf0GoldReviewWorkbench from '@/components/Mf0GoldReviewWorkbench.vue'
import Mf0InferenceWorkbench from '@/components/Mf0InferenceWorkbench.vue'
import Mf0EvaluationWorkbench from '@/components/Mf0EvaluationWorkbench.vue'
import Mf0QloraWorkbench from '@/components/Mf0QloraWorkbench.vue'
import Mf1SourceWorkspace from '@/components/Mf1SourceWorkspace.vue'
import Mf2DatasetWorkbench from '@/components/Mf2DatasetWorkbench.vue'
import { fetchInferencePairs, type Mf0InferencePair } from '@/api/inference'
import {
  confirmAutoDLHostKey,
  createAutoDLProfile,
  fetchAutoDLPreflights,
  fetchAutoDLProfiles,
  fetchRemoteTask,
  fetchRemoteTasks,
  parseAutoDLSshCommand,
  probeAutoDLHostKey,
  startAutoDLPreflight,
  startToolchainBootstrap,
  type AutoDLAuthKind,
  type AutoDLHostKeyProbe,
  type AutoDLPreflight,
  type AutoDLProfile,
  type AutoDLRemoteTask,
  type ParsedSshCommand,
} from '@/api/autodl'

const status = ref<SystemStatus | null>(null)
const mf0Plan = ref<Mf0Plan | null>(null)
const loading = ref(false)
const error = ref('')
const selectionSources = ref<Mf0SelectionSourceInput[]>([])
const selectionGenerations = ref<Mf0SelectionGeneration[]>([])
const selectionTargetChunks = ref(200)
const permanentNeverTrainConfirmed = ref(false)
const selectionBusy = ref(false)
const selectionError = ref('')
const selectionResult = ref<Mf0SelectionPreparationResult | null>(null)
const autodlProfiles = ref<AutoDLProfile[]>([])
const selectedAutoDLProfileId = ref('')
const autodlSshCommand = ref('')
const autodlParsed = ref<ParsedSshCommand | null>(null)
const autodlProfileName = ref('我的 AutoDL 实例')
const autodlAuthKind = ref<AutoDLAuthKind>('password')
const autodlSecret = ref('')
const autodlIdentityFile = ref('')
const autodlBusy = ref(false)
const autodlError = ref('')
const autodlPendingProbe = ref<AutoDLHostKeyProbe | null>(null)
const autodlHostKeyConfirmedByUser = ref(false)
const autodlPreflights = ref<AutoDLPreflight[]>([])
const autodlLastResult = ref<AutoDLPreflight | null>(null)
const autodlRemoteTasks = ref<AutoDLRemoteTask[]>([])
const autodlLastRemoteTask = ref<AutoDLRemoteTask | null>(null)
const goldWorkbench = ref<InstanceType<typeof Mf0GoldReviewWorkbench> | null>(null)
const inferenceWorkbench = ref<InstanceType<typeof Mf0InferenceWorkbench> | null>(null)
const evaluationWorkbench = ref<InstanceType<typeof Mf0EvaluationWorkbench> | null>(null)
const qloraWorkbench = ref<InstanceType<typeof Mf0QloraWorkbench> | null>(null)
const mf1SourceWorkspace = ref<InstanceType<typeof Mf1SourceWorkspace> | null>(null)
const mf2DatasetWorkbench = ref<InstanceType<typeof Mf2DatasetWorkbench> | null>(null)
const activeWorkspace = ref<'overview' | 'dataset'>('overview')
const navigationNotice = ref('')
const inferencePairs = ref<Mf0InferencePair[]>([])

const stageLabel = computed(() => status.value?.stage ?? 'MF-0')
const canPrepareSelection = computed(
  () =>
    selectionSources.value.length >= (mf0Plan.value?.selection_policy.minimum_works ?? 5) &&
    selectionTargetChunks.value >= (mf0Plan.value?.selection_policy.minimum_chunks ?? 150) &&
    selectionTargetChunks.value <= (mf0Plan.value?.selection_policy.maximum_chunks ?? 300) &&
    permanentNeverTrainConfirmed.value &&
    !selectionBusy.value,
)
const currentSelectionGenerationCount = computed(
  () => selectionGenerations.value.filter((item) => item.contract_status === 'current').length,
)
const supersededSelectionGenerationCount = computed(
  () => selectionGenerations.value.filter((item) => item.contract_status === 'superseded').length,
)
const selectedAutoDLProfile = computed(
  () => autodlProfiles.value.find((profile) => profile.id === selectedAutoDLProfileId.value) ?? null,
)
const selectedToolchainBootstrapSucceeded = computed(() =>
  autodlRemoteTasks.value.some(
    (task) =>
      task.profile_id === selectedAutoDLProfileId.value &&
      task.phase === 'bootstrap_toolchain' &&
      task.state === 'succeeded' &&
      task.toolchain_lock_sha256 === mf0Plan.value?.contract_hashes.toolchain_lock_sha256,
  ),
)
const canCreateAutoDLProfile = computed(
  () =>
    autodlParsed.value !== null &&
    autodlProfileName.value.trim().length > 0 &&
    (autodlAuthKind.value === 'private_key' || autodlSecret.value.length > 0) &&
    (autodlAuthKind.value === 'password' || autodlIdentityFile.value.trim().length > 0) &&
    !autodlBusy.value,
)

function switchWorkspace(next: 'overview' | 'dataset') {
  if (next === activeWorkspace.value) return
  if (!(mf2DatasetWorkbench.value?.flushBeforeClose() ?? true)) {
    navigationNotice.value = '请先完成或撤销 MF-2 中未保存的选择，或等待当前操作完成。'
    return
  }
  if (activeWorkspace.value === 'overview' && !(mf1SourceWorkspace.value?.flushBeforeClose() ?? true)) {
    navigationNotice.value = '请先保存或撤销来源、候选或多教师工作台中的修改。'
    return
  }
  navigationNotice.value = ''
  activeWorkspace.value = next
}

function titleFromPath(path: string) {
  const filename = path.split(/[\\/]/).pop() ?? path
  return filename.replace(/\.(txt|md|markdown|epub)$/i, '')
}

async function pickSelectionFiles() {
  selectionError.value = ''
  const picker = window.pywebview?.api?.select_model_selection_files
  if (!picker) {
    selectionError.value = '当前不是桌面运行环境，无法打开本机文件选择器。'
    return
  }
  try {
    const paths = await picker()
    const known = new Set(selectionSources.value.map((source) => source.path.toLowerCase()))
    let changed = false
    for (const path of paths) {
      if (!known.has(path.toLowerCase())) {
        selectionSources.value.push({ path, title: titleFromPath(path), author: '' })
        known.add(path.toLowerCase())
        changed = true
      }
    }
    if (changed) permanentNeverTrainConfirmed.value = false
  } catch (reason) {
    selectionError.value = reason instanceof Error ? reason.message : '选择小说文件失败'
  }
}

function removeSelectionSource(index: number) {
  selectionSources.value.splice(index, 1)
  permanentNeverTrainConfirmed.value = false
}

async function refreshSelectionGenerations() {
  try {
    selectionGenerations.value = await fetchMf0SelectionGenerations()
  } catch (reason) {
    selectionError.value = reason instanceof Error ? reason.message : '读取选型数据失败'
  }
}

async function prepareSelection() {
  if (!canPrepareSelection.value) return
  selectionBusy.value = true
  selectionError.value = ''
  selectionResult.value = null
  try {
    selectionResult.value = await prepareMf0SelectionGeneration({
      sources: selectionSources.value,
      target_chunks: selectionTargetChunks.value,
    })
    await refreshSelectionGenerations()
  } catch (reason) {
    selectionError.value = reason instanceof Error ? reason.message : '模型选型数据冻结失败'
  } finally {
    selectionBusy.value = false
  }
}

async function refreshStatus() {
  loading.value = true
  error.value = ''
  try {
    const [systemStatus, plan] = await Promise.all([fetchSystemStatus(), fetchMf0Plan()])
    status.value = systemStatus
    mf0Plan.value = plan
  } catch (reason) {
    status.value = null
    mf0Plan.value = null
    error.value = reason instanceof Error ? reason.message : '无法连接本地控制面'
  } finally {
    loading.value = false
  }
}

async function parseAutoDLCommand() {
  autodlBusy.value = true
  autodlError.value = ''
  autodlParsed.value = null
  try {
    autodlParsed.value = await parseAutoDLSshCommand(autodlSshCommand.value)
    autodlIdentityFile.value = autodlParsed.value.identity_file ?? ''
    if (autodlParsed.value.identity_file) autodlAuthKind.value = 'private_key'
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : 'SSH 命令解析失败'
  } finally {
    autodlBusy.value = false
  }
}

async function refreshAutoDLProfiles() {
  try {
    autodlProfiles.value = await fetchAutoDLProfiles()
    if (
      autodlProfiles.value.length > 0 &&
      !autodlProfiles.value.some((profile) => profile.id === selectedAutoDLProfileId.value)
    ) {
      selectedAutoDLProfileId.value = autodlProfiles.value[0].id
    }
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '读取 AutoDL 实例失败'
  }
}

async function createParsedAutoDLProfile() {
  if (!autodlParsed.value || !canCreateAutoDLProfile.value) return
  autodlBusy.value = true
  autodlError.value = ''
  try {
    const profile = await createAutoDLProfile({
      name: autodlProfileName.value.trim(),
      host: autodlParsed.value.host,
      port: autodlParsed.value.port,
      username: autodlParsed.value.username,
      auth_kind: autodlAuthKind.value,
      identity_file:
        autodlAuthKind.value === 'private_key' ? autodlIdentityFile.value.trim() : null,
      secret: autodlSecret.value || null,
    })
    autodlSecret.value = ''
    autodlProfiles.value.unshift(profile)
    selectedAutoDLProfileId.value = profile.id
    autodlPendingProbe.value = null
    autodlHostKeyConfirmedByUser.value = false
    autodlLastResult.value = null
    autodlPreflights.value = []
    autodlLastRemoteTask.value = null
    autodlRemoteTasks.value = []
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '保存 AutoDL 实例失败'
  } finally {
    autodlBusy.value = false
  }
}

async function pickAutoDLIdentityFile() {
  const picker = window.pywebview?.api?.select_ssh_identity_file
  if (!picker) {
    autodlError.value = '当前不是桌面运行环境，无法打开私钥选择器。'
    return
  }
  try {
    const selected = await picker()
    if (selected) autodlIdentityFile.value = selected
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '选择SSH私钥失败'
  }
}

async function probeSelectedAutoDLHostKey() {
  if (!selectedAutoDLProfile.value) return
  autodlBusy.value = true
  autodlError.value = ''
  autodlPendingProbe.value = null
  autodlHostKeyConfirmedByUser.value = false
  try {
    const probe = await probeAutoDLHostKey(selectedAutoDLProfile.value.id)
    autodlPendingProbe.value = probe
    if (!probe.confirmation_required) await refreshAutoDLProfiles()
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '主机指纹探测失败'
  } finally {
    autodlBusy.value = false
  }
}

async function confirmSelectedAutoDLHostKey() {
  if (
    !selectedAutoDLProfile.value ||
    !autodlPendingProbe.value ||
    !autodlHostKeyConfirmedByUser.value
  )
    return
  autodlBusy.value = true
  autodlError.value = ''
  try {
    autodlPendingProbe.value = await confirmAutoDLHostKey(
      selectedAutoDLProfile.value.id,
      autodlPendingProbe.value,
    )
    autodlHostKeyConfirmedByUser.value = false
    await refreshAutoDLProfiles()
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '主机指纹确认失败'
  } finally {
    autodlBusy.value = false
  }
}

async function refreshAutoDLPreflights(profileId = selectedAutoDLProfileId.value) {
  if (!profileId) {
    autodlPreflights.value = []
    return
  }
  try {
    const preflights = await fetchAutoDLPreflights(profileId)
    if (selectedAutoDLProfileId.value === profileId) {
      autodlPreflights.value = preflights.filter((item) => item.profile_id === profileId)
    }
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '读取 preflight 记录失败'
  }
}

async function refreshAutoDLRemoteTasks(profileId = selectedAutoDLProfileId.value) {
  if (!profileId) {
    autodlRemoteTasks.value = []
    return
  }
  try {
    const tasks = await fetchRemoteTasks(profileId)
    if (selectedAutoDLProfileId.value === profileId) {
      autodlRemoteTasks.value = tasks.filter(
        (item) => item.profile_id === profileId && item.phase === 'bootstrap_toolchain',
      )
    }
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '读取工具链任务记录失败'
  }
}

function onAutoDLProfileChanged() {
  autodlPendingProbe.value = null
  autodlHostKeyConfirmedByUser.value = false
  autodlLastResult.value = null
  autodlPreflights.value = []
  autodlLastRemoteTask.value = null
  autodlRemoteTasks.value = []
  void refreshAutoDLPreflights(selectedAutoDLProfileId.value)
  void refreshAutoDLRemoteTasks(selectedAutoDLProfileId.value)
}

async function runSelectedAutoDLPreflight(phase: 'host' | 'training') {
  if (!selectedAutoDLProfile.value?.hostkey_confirmed_at) return
  if (phase === 'training' && !selectedToolchainBootstrapSucceeded.value) return
  autodlBusy.value = true
  autodlError.value = ''
  autodlLastResult.value = null
  try {
    autodlLastResult.value = await startAutoDLPreflight(selectedAutoDLProfile.value.id, phase)
    await Promise.all([refreshAutoDLProfiles(), refreshAutoDLPreflights()])
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : 'AutoDL preflight 执行失败'
  } finally {
    autodlBusy.value = false
  }
}

async function startSelectedToolchainBootstrap() {
  if (!selectedAutoDLProfile.value?.hostkey_confirmed_at || !selectedAutoDLProfile.value.instance_marker)
    return
  autodlBusy.value = true
  autodlError.value = ''
  autodlLastRemoteTask.value = null
  try {
    autodlLastRemoteTask.value = await startToolchainBootstrap(selectedAutoDLProfile.value.id)
    await Promise.all([refreshAutoDLProfiles(), refreshAutoDLRemoteTasks()])
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '固定工具链安装任务提交失败'
  } finally {
    autodlBusy.value = false
  }
}

async function reconcileAutoDLRemoteTask(taskId: string) {
  const current = autodlRemoteTasks.value.find((task) => task.id === taskId)
  if (!current || !['submitting', 'running', 'remote_unknown'].includes(current.state)) return
  autodlBusy.value = true
  autodlError.value = ''
  try {
    autodlLastRemoteTask.value =
      current.state === 'submitting' || current.state === 'remote_unknown'
        ? await startToolchainBootstrap(current.profile_id, current.request_id)
        : await fetchRemoteTask(taskId)
    await Promise.all([refreshAutoDLProfiles(), refreshAutoDLRemoteTasks()])
  } catch (reason) {
    autodlError.value = reason instanceof Error ? reason.message : '工具链任务对账失败'
  } finally {
    autodlBusy.value = false
  }
}

window.__modelFactoryFlushBeforeClose = async () =>
  !selectionBusy.value &&
  !autodlBusy.value &&
  (mf1SourceWorkspace.value?.flushBeforeClose() ?? true) &&
  (mf2DatasetWorkbench.value?.flushBeforeClose() ?? true) &&
  (goldWorkbench.value?.flushBeforeClose() ?? true) &&
  (inferenceWorkbench.value?.flushBeforeClose() ?? true) &&
  (evaluationWorkbench.value?.flushBeforeClose() ?? true) &&
  (qloraWorkbench.value?.flushBeforeClose() ?? true)
onMounted(() =>
  Promise.all([
    refreshStatus(),
    refreshSelectionGenerations(),
    fetchInferencePairs().then((pairs) => (inferencePairs.value = pairs)),
    (async () => {
      await refreshAutoDLProfiles()
      await Promise.all([
        refreshAutoDLPreflights(selectedAutoDLProfileId.value),
        refreshAutoDLRemoteTasks(selectedAutoDLProfileId.value),
      ])
    })(),
  ]),
)
</script>

<template>
  <n-config-provider :theme-overrides="themeOverrides" :locale="zhCN">
    <n-global-style />
    <div class="app-shell">
      <aside class="sidebar">
        <div class="brand-mark">NA</div>
        <div class="brand-copy">
          <strong>MODEL FACTORY</strong>
          <span>Novel Agent / 中文模型工厂</span>
        </div>

        <nav aria-label="主导航">
          <button class="nav-item" :class="{ 'nav-item--active': activeWorkspace === 'overview' }" type="button" @click="switchWorkspace('overview')">
            <span class="nav-index">01</span>
            <span>系统总览</span>
          </button>
          <button class="nav-item" :class="{ 'nav-item--active': activeWorkspace === 'dataset' }" type="button" @click="switchWorkspace('dataset')">
            <span class="nav-index">02</span>
            <span>Training Dataset</span>
          </button>
        </nav>

        <div class="scope-block">
          <span class="eyebrow eyebrow--dark">V1 SCOPE</span>
          <p>一个中文 7B/8B 基础模型，一个拆书原子提取 LoRA。</p>
          <dl>
            <div><dt>语言</dt><dd>仅中文小说</dd></div>
            <div><dt>能力</dt><dd>book_atom_extraction</dd></div>
            <div><dt>运行</dt><dd>本机控制面 + AutoDL</dd></div>
          </dl>
        </div>

        <div class="sidebar-footer">
          <span class="connection-dot" :class="{ 'connection-dot--online': status }" />
          {{ status ? '本地控制面已连接' : '等待本地控制面' }}
        </div>
      </aside>

      <main class="workspace">
        <header class="topbar">
          <div>
            <span class="eyebrow">IMPLEMENTATION BASELINE</span>
            <h1>模型工厂控制台</h1>
          </div>
          <button class="refresh-button" type="button" :disabled="loading" @click="refreshStatus">
            {{ loading ? '正在检查…' : '重新检查' }}
          </button>
        </header>

        <p v-if="navigationNotice" class="error-banner" role="alert">{{ navigationNotice }}</p>

        <Mf2DatasetWorkbench v-if="activeWorkspace === 'dataset'" ref="mf2DatasetWorkbench" />

        <template v-if="activeWorkspace === 'overview'">
        <section class="hero-strip">
          <div>
            <span class="stage-chip">{{ stageLabel }}</span>
            <h2>独立桌面基线已经启动</h2>
            <p>
              当前纵切只证明 Model Factory 拥有自己的进程、数据目录、SQLite 和 API，
              不读取 Novel-Agent 数据库，也不冒充已经完成训练。
            </p>
          </div>
          <div class="hero-code" aria-label="当前能力契约">
            <span>CAPABILITY</span>
            <code>book_atom_extraction</code>
          </div>
        </section>

        <p v-if="error" class="error-banner" role="alert">{{ error }}</p>

        <section class="metrics" aria-label="运行状态">
          <article>
            <span class="metric-label">CONTROL PLANE</span>
            <strong>{{ status ? 'ONLINE' : loading ? 'CHECKING' : 'UNKNOWN' }}</strong>
            <small>FastAPI / dynamic loopback port</small>
          </article>
          <article>
            <span class="metric-label">DATABASE</span>
            <strong>{{ status?.schemaVersion ?? '—' }}</strong>
            <small>独立 SQLite migration</small>
          </article>
          <article>
            <span class="metric-label">VERSION</span>
            <strong>{{ status?.version ?? '0.1.0' }}</strong>
            <small>local-only development build</small>
          </article>
          <article>
            <span class="metric-label">LANGUAGE</span>
            <strong>{{ status?.language ?? 'zh-CN' }}</strong>
            <small>永久限定中文小说</small>
          </article>
        </section>

        <Mf1SourceWorkspace ref="mf1SourceWorkspace" />

        <section class="model-selection-section" aria-label="MF-0F 模型选型契约">
          <div class="section-heading">
            <div>
              <span class="eyebrow">REAL MODEL VALIDATION</span>
              <h2>一次性基础模型选型</h2>
            </div>
            <span class="truth-note">固定 revision · 选型作品永久 never-train</span>
          </div>
          <div class="candidate-grid">
            <article v-for="candidate in mf0Plan?.candidates ?? []" :key="candidate.id">
              <span class="candidate-role">
                {{ candidate.role === 'baseline_default' ? '默认基线' : '一次性挑战者' }}
              </span>
              <strong>{{ candidate.repository }}</strong>
              <code>{{ candidate.revision }}</code>
              <small v-if="candidate.thinking === 'disabled'">thinking 已强制关闭</small>
              <small v-else>原生 Instruct 模式</small>
            </article>
            <article class="selection-policy-card">
              <span class="candidate-role">预注册硬门</span>
              <strong v-if="mf0Plan">
                {{ mf0Plan.selection_policy.minimum_works }} 部作品 /
                {{ mf0Plan.selection_policy.minimum_chunks }}–{{ mf0Plan.selection_policy.maximum_chunks }} chunks
              </strong>
              <strong v-else>等待读取冻结契约</strong>
              <code>partition=model_selection</code>
              <small>
                输出 {{ mf0Plan?.selection_policy.raw_output_contract ?? 'book-atom-candidate/v1' }}
              </small>
              <small>任一门失败，继续使用 Qwen2.5-7B</small>
              <a class="runner-download" href="/api/v1/mf0/preflight-runner" download>
                下载 AutoDL preflight runner
              </a>
            </article>
          </div>
        </section>

        <section class="selection-preparation-section" aria-label="MF-0 选型数据准备">
          <div class="section-heading">
            <div>
              <span class="eyebrow">MODEL SELECTION DATA</span>
              <h2>冻结一次性模型选型作品</h2>
            </div>
            <span class="truth-note">创建后不可覆盖；整部作品永久不得用于训练</span>
          </div>

          <div class="selection-workbench">
            <div class="selection-toolbar">
              <button
                class="refresh-button"
                type="button"
                :disabled="selectionBusy"
                @click="pickSelectionFiles"
              >
                选择 TXT / Markdown / EPUB 小说
              </button>
              <span>
                已选择 {{ selectionSources.length }} 部；最低
                {{ mf0Plan?.selection_policy.minimum_works ?? 5 }} 部
              </span>
              <label>
                目标 chunks
                <input v-model.number="selectionTargetChunks" type="number" min="150" max="300" />
              </label>
            </div>

            <div v-if="selectionSources.length" class="selection-source-list">
              <article v-for="(source, index) in selectionSources" :key="source.path">
                <div class="selection-source-number">{{ String(index + 1).padStart(2, '0') }}</div>
                <div class="selection-source-fields">
                  <input v-model="source.title" aria-label="作品名" placeholder="作品名" />
                  <input v-model="source.author" aria-label="作者" placeholder="作者（可留空）" />
                  <code :title="source.path">{{ source.path }}</code>
                </div>
                <button type="button" class="source-remove" @click="removeSelectionSource(index)">
                  移除
                </button>
              </article>
            </div>
            <p v-else class="selection-empty">尚未选择作品。第一轮请准备至少5部彼此不同的中文小说。</p>

            <label class="never-train-confirmation">
              <input v-model="permanentNeverTrainConfirmed" type="checkbox" />
              <span>
                我确认：这些整部作品永久划入 <code>model_selection / never-train</code>，以后不能用于
                训练、validation、最终测试或 few-shot。
              </span>
            </label>

            <p v-if="selectionError" class="error-banner" role="alert">{{ selectionError }}</p>
            <div v-if="selectionResult" class="selection-success" role="status">
              <strong>冻结并完整校验通过</strong>
              <span>{{ selectionResult.work_count }} 部 / {{ selectionResult.chunk_count }} chunks</span>
              <code>{{ selectionResult.generation_id }} · {{ selectionResult.root_sha256 }}</code>
              <small>{{ selectionResult.manifest_path }}</small>
            </div>

            <div class="selection-submit-row">
              <span>
                当前契约 {{ currentSelectionGenerationCount }} 个不可变 generation
                <template v-if="supersededSelectionGenerationCount">
                  · 旧契约 {{ supersededSelectionGenerationCount }} 个（禁止用于正式 A/B）
                </template>
              </span>
              <button
                class="selection-submit"
                type="button"
                :disabled="!canPrepareSelection"
                @click="prepareSelection"
              >
                {{ selectionBusy ? '正在冻结并校验…' : '冻结选型数据' }}
              </button>
            </div>
          </div>
        </section>

        <Mf0GoldReviewWorkbench ref="goldWorkbench" :generations="selectionGenerations" />

        <section class="autodl-section" aria-label="AutoDL 连接与环境检查">
          <div class="section-heading">
            <div>
              <span class="eyebrow">AUTODL CONTROL PLANE</span>
              <h2>连接实例并运行真实 preflight</h2>
            </div>
            <span class="truth-note">不自动接受主机指纹 · 凭据只进 Windows Credential Manager</span>
          </div>

          <p v-if="autodlError" class="error-banner" role="alert">{{ autodlError }}</p>
          <div class="autodl-grid">
            <article class="autodl-panel">
              <div class="autodl-panel-heading">
                <span>01</span>
                <div><strong>新增连接配置</strong><small>粘贴 AutoDL 控制台给出的 SSH 命令</small></div>
              </div>
              <label class="autodl-field autodl-field--wide">
                <span>SSH命令</span>
                <textarea
                  v-model="autodlSshCommand"
                  rows="3"
                  spellcheck="false"
                  placeholder="ssh -p 22440 root@connect.example.com"
                />
              </label>
              <button
                class="refresh-button"
                type="button"
                :disabled="autodlBusy || !autodlSshCommand.trim()"
                @click="parseAutoDLCommand"
              >
                严格解析命令
              </button>

              <div v-if="autodlParsed" class="autodl-parsed">
                <code>{{ autodlParsed.username }}@{{ autodlParsed.host }}:{{ autodlParsed.port }}</code>
                <span>命令只用于解析，不执行其中任何附加内容。</span>
              </div>

              <div class="autodl-form-grid">
                <label class="autodl-field">
                  <span>实例名称</span>
                  <input v-model="autodlProfileName" maxlength="80" />
                </label>
                <label class="autodl-field">
                  <span>认证方式</span>
                  <select v-model="autodlAuthKind">
                    <option value="password">SSH密码</option>
                    <option value="private_key">专用私钥</option>
                  </select>
                </label>
                <label v-if="autodlAuthKind === 'private_key'" class="autodl-field autodl-field--wide">
                  <span>私钥文件</span>
                  <span class="autodl-path-picker">
                    <input
                      v-model="autodlIdentityFile"
                      autocomplete="off"
                      placeholder="C:\ssh\autodl_key"
                    />
                    <button type="button" class="refresh-button" @click="pickAutoDLIdentityFile">选择</button>
                  </span>
                </label>
                <label class="autodl-field autodl-field--wide">
                  <span>{{ autodlAuthKind === 'password' ? 'SSH密码' : '私钥口令（没有可留空）' }}</span>
                  <input
                    v-model="autodlSecret"
                    type="password"
                    autocomplete="new-password"
                    :placeholder="autodlAuthKind === 'password' ? '保存到 Windows Credential Manager' : '可留空'"
                  />
                </label>
              </div>
              <button
                class="selection-submit"
                type="button"
                :disabled="!canCreateAutoDLProfile"
                @click="createParsedAutoDLProfile"
              >
                {{ autodlBusy ? '正在保存…' : '保存实例配置' }}
              </button>
            </article>

            <article class="autodl-panel">
              <div class="autodl-panel-heading">
                <span>02</span>
                <div><strong>确认主机身份</strong><small>首次只探测公钥，不会读取密码或私钥</small></div>
              </div>
              <label class="autodl-field autodl-field--wide">
                <span>实例</span>
                <select v-model="selectedAutoDLProfileId" @change="onAutoDLProfileChanged">
                  <option value="">请选择实例</option>
                  <option v-for="profile in autodlProfiles" :key="profile.id" :value="profile.id">
                    {{ profile.name }} · {{ profile.host }}:{{ profile.port }}
                  </option>
                </select>
              </label>

              <div v-if="selectedAutoDLProfile" class="autodl-profile-summary">
                <span
                  class="status-pill"
                  :class="{ 'status-pill--active': selectedAutoDLProfile.hostkey_confirmed_at }"
                >
                  {{ selectedAutoDLProfile.hostkey_confirmed_at ? '指纹已固定' : '等待确认指纹' }}
                </span>
                <code>{{ selectedAutoDLProfile.username }}@{{ selectedAutoDLProfile.host }}:{{ selectedAutoDLProfile.port }}</code>
                <small>
                  {{ selectedAutoDLProfile.auth_kind === 'password' ? '密码凭据' : '专用私钥' }} ·
                  {{ selectedAutoDLProfile.has_credential ? 'Credential Manager已保存' : '无口令' }}
                </small>
              </div>

              <button
                class="refresh-button"
                type="button"
                :disabled="autodlBusy || !selectedAutoDLProfile"
                @click="probeSelectedAutoDLHostKey"
              >
                {{ selectedAutoDLProfile?.hostkey_confirmed_at ? '重新核对指纹' : '探测主机指纹' }}
              </button>

              <div v-if="autodlPendingProbe" class="hostkey-card">
                <span>{{ autodlPendingProbe.endpoint }}</span>
                <strong>{{ autodlPendingProbe.algorithm }}</strong>
                <code>{{ autodlPendingProbe.fingerprint }}</code>
                <template v-if="autodlPendingProbe.confirmation_required">
                  <label class="hostkey-confirmation">
                    <input v-model="autodlHostKeyConfirmedByUser" type="checkbox" />
                    <span>我已在 AutoDL 控制台核对以上算法和完整 SHA256 指纹。</span>
                  </label>
                  <button
                    class="selection-submit"
                    type="button"
                    :disabled="autodlBusy || !autodlHostKeyConfirmedByUser"
                    @click="confirmSelectedAutoDLHostKey"
                  >
                    再次探测并固定该指纹
                  </button>
                </template>
                <span v-else class="hostkey-trusted">本机记录与当前远端指纹一致</span>
              </div>
            </article>

            <article class="autodl-panel autodl-panel--full">
              <div class="autodl-panel-heading">
                <span>03</span>
                <div>
                  <strong>先主机检查</strong>
                  <small>写入并校验远端实例 marker；这一步成功后才能提交固定工具链任务</small>
                </div>
              </div>
              <div class="preflight-toolbar">
                <span>host / GPU 基础 preflight</span>
                <button
                  class="selection-submit"
                  type="button"
                  :disabled="autodlBusy || !selectedAutoDLProfile?.hostkey_confirmed_at"
                  @click="runSelectedAutoDLPreflight('host')"
                >
                  {{ autodlBusy ? '正在连接并检查...' : '运行主机检查' }}
                </button>
              </div>
              <div
                v-if="autodlLastResult?.phase === 'host'"
                class="preflight-result"
                :data-state="autodlLastResult.state"
              >
                <strong>{{ autodlLastResult.state }}</strong>
                <span>{{ autodlLastResult.run_id }}</span>
                <span v-if="autodlLastResult.queue_position">
                  队列第 {{ autodlLastResult.queue_position }} 位
                </span>
                <code v-if="autodlLastResult.receipt_sha256">{{ autodlLastResult.receipt_sha256 }}</code>
                <small v-if="autodlLastResult.error_code">{{ autodlLastResult.error_code }}</small>
              </div>
            </article>

            <article class="autodl-panel autodl-panel--full">
              <div class="autodl-panel-heading">
                <span>04</span>
                <div>
                  <strong>安装固定工具链</strong>
                  <small>只会上传并调用已冻结 hash 的 bootstrap runner，不能输入任意远端命令</small>
                </div>
              </div>
              <div class="preflight-toolbar">
                <span>host marker -&gt; fixed toolchain bootstrap -&gt; immutable receipts</span>
                <button
                  class="selection-submit"
                  type="button"
                  :disabled="autodlBusy || !selectedAutoDLProfile?.hostkey_confirmed_at || !selectedAutoDLProfile?.instance_marker"
                  @click="startSelectedToolchainBootstrap"
                >
                  {{ autodlBusy ? '正在提交 bootstrap...' : '提交 bootstrap' }}
                </button>
              </div>
              <p class="autodl-caveat">
                仅主机检查已经成功并绑定 marker 的实例可以提交。提交后 <code>running</code> 与
                <code>remote_unknown</code> 不是成功结论，必须手动刷新/对账远端阶段收据。
              </p>

              <div
                v-if="autodlLastRemoteTask"
                class="preflight-result"
                :data-state="autodlLastRemoteTask.state"
              >
                <strong>{{ autodlLastRemoteTask.state }}</strong>
                <span>{{ autodlLastRemoteTask.phase }} &middot; {{ autodlLastRemoteTask.run_id }}</span>
                <span v-if="autodlLastRemoteTask.queue_position">
                  队列第 {{ autodlLastRemoteTask.queue_position }} 位
                </span>
                <code>{{ autodlLastRemoteTask.toolchain_lock_sha256 }}</code>
                <small v-if="autodlLastRemoteTask.error_code">{{ autodlLastRemoteTask.error_code }}</small>
              </div>

              <div v-if="autodlRemoteTasks.length" class="preflight-history">
                <div v-for="task in autodlRemoteTasks.slice(0, 5)" :key="task.id">
                  <span class="status-pill" :class="{ 'status-pill--active': task.state === 'succeeded' }">
                    {{ task.state }}
                  </span>
                  <strong>{{ task.phase }}</strong>
                  <span v-if="task.queue_position">队列第 {{ task.queue_position }} 位</span>
                  <code :title="task.runner_sha256">runner {{ task.runner_sha256.slice(0, 12) }}</code>
                  <code :title="task.toolchain_lock_sha256">lock {{ task.toolchain_lock_sha256.slice(0, 12) }}</code>
                  <small>{{ task.error_code ?? task.finished_at ?? task.created_at }}</small>
                  <button
                    v-if="task.state === 'submitting' || task.state === 'running' || task.state === 'remote_unknown'"
                    class="refresh-button"
                    type="button"
                    :disabled="autodlBusy"
                    @click="reconcileAutoDLRemoteTask(task.id)"
                  >
                    {{ task.state === 'running' ? '刷新/对账' : '恢复提交' }}
                  </button>
                </div>
              </div>
              <p v-else class="selection-empty">尚无固定工具链任务记录。</p>
            </article>

            <article class="autodl-panel autodl-panel--full">
              <div class="autodl-panel-heading">
                <span>05</span>
                <div>
                  <strong>训练预检</strong>
                  <small>后端只接受同一 profile、同一 toolchain lock 的成功 bootstrap 任务</small>
                </div>
              </div>
              <div class="preflight-toolbar">
                <span>generation runtime / venv CLI / LLaMA-Factory / llama.cpp</span>
                <button
                  class="selection-submit"
                  type="button"
                  :disabled="autodlBusy || !selectedAutoDLProfile?.hostkey_confirmed_at || !selectedToolchainBootstrapSucceeded"
                  @click="runSelectedAutoDLPreflight('training')"
                >
                  {{ autodlBusy ? '正在运行预检...' : '执行预检' }}
                </button>
              </div>
              <p class="autodl-caveat">
                本地 mock、单元测试和打包 smoke 只证明控制面契约，绝不代表真实 AutoDL 已安装工具链或训练通过。
              </p>
              <div
                v-if="autodlLastResult?.phase === 'training'"
                class="preflight-result"
                :data-state="autodlLastResult.state"
              >
                <strong>{{ autodlLastResult.state }}</strong>
                <span>{{ autodlLastResult.run_id }}</span>
                <span v-if="autodlLastResult.queue_position">
                  队列第 {{ autodlLastResult.queue_position }} 位
                </span>
                <code v-if="autodlLastResult.receipt_sha256">{{ autodlLastResult.receipt_sha256 }}</code>
                <small v-if="autodlLastResult.error_code">{{ autodlLastResult.error_code }}</small>
              </div>
              <div v-if="autodlPreflights.length" class="preflight-history">
                <div v-for="item in autodlPreflights.slice(0, 5)" :key="item.id">
                  <span class="status-pill" :class="{ 'status-pill--active': item.state === 'succeeded' }">
                    {{ item.state }}
                  </span>
                  <strong>{{ item.phase }}</strong>
                  <span v-if="item.queue_position">队列第 {{ item.queue_position }} 位</span>
                  <code>{{ item.run_id }}</code>
                  <small>{{ item.error_code ?? item.finished_at ?? item.created_at }}</small>
                </div>
              </div>
            </article>


          </div>
        </section>

        <Mf0InferenceWorkbench
          ref="inferenceWorkbench"
          :profiles="autodlProfiles"
          @pairs-changed="inferencePairs = $event"
        />

        <Mf0EvaluationWorkbench ref="evaluationWorkbench" :pairs="inferencePairs" />

        <Mf0QloraWorkbench ref="qloraWorkbench" :profiles="autodlProfiles" />

        <section class="roadmap-section">
          <div class="section-heading">
            <div>
              <span class="eyebrow">DELIVERY PATH</span>
              <h2>V1 实施链</h2>
            </div>
            <span class="truth-note">只有真实验收通过才会改变阶段状态</span>
          </div>

          <ol class="roadmap-list">
            <li class="roadmap-item roadmap-item--active">
              <span class="roadmap-number">MF-0</span>
              <div><strong>桌面基线与一次性模型选型</strong><p>当前：桌面基线已封版，正在准备真实选型数据与 AutoDL preflight。</p></div>
              <span class="status-pill status-pill--active">进行中</span>
            </li>
            <li class="roadmap-item roadmap-item--active">
              <span class="roadmap-number">MF-1B</span>
              <div><strong>来源、原子候选与人工审核</strong><p>进行中：来源与作品分区已封版；已接入 raw/parsed/bound 候选、逐字绑定、消歧 revision、人工决策和双链回查。</p></div>
              <span class="status-pill status-pill--active">进行中</span>
            </li>
            <li class="roadmap-item">
              <span class="roadmap-number">MF-3</span>
              <div><strong>多教师蒸馏矩阵</strong><p>候选生成、交叉复核、预算和原始响应收据。</p></div>
              <span class="status-pill">待开始</span>
            </li>
            <li class="roadmap-item">
              <span class="roadmap-number">MF-2</span>
              <div><strong>不可变 Training Dataset</strong><p>整书 split、污染隔离、manifest 和 nonreplace publish。</p></div>
              <span class="status-pill">待开始</span>
            </li>
            <li class="roadmap-item">
              <span class="roadmap-number">MF-4—7</span>
              <div><strong>AutoDL、训练、评测与模型包</strong><p>QLoRA、resume、GGUF、sealed test 和 Novel-Agent 模型包。</p></div>
              <span class="status-pill">待开始</span>
            </li>
          </ol>
        </section>
        </template>
      </main>
    </div>
  </n-config-provider>
</template>
