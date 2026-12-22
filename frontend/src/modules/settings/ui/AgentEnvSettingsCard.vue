<template>
  <section class="agent-env-settings settings-page" aria-labelledby="account-env-title">
    <div class="env-editor-toolbar">
      <h2 id="account-env-title" class="settings-section-title">环境变量</h2>
      <div class="env-editor-actions">
        <a-button
          class="settings-card-refresh lucide-icon-btn"
          type="text"
          :loading="loading"
          :disabled="saving || dirty"
          title="刷新环境变量"
          aria-label="刷新环境变量"
          @click="loadAgentEnv"
        >
          <template #icon><RefreshCw :size="16" /></template>
        </a-button>
        <a-button class="lucide-icon-btn" id="env-add" :disabled="busy || !loaded" @click="addRow">
          <Plus :size="14" aria-hidden="true" />
          添加变量
        </a-button>
      </div>
    </div>
    <a-alert v-if="loadError" type="error" :message="loadError" show-icon />
    <a-spin :spinning="loading">
      <div v-if="rows.length" class="env-rows">
        <div v-for="(row, index) in rows" :key="row.id" class="env-row">
          <div class="env-key-cell">
            <span v-if="row.saved" class="env-key">{{ row.key }}</span>
            <a-input
              v-else
              :disabled="busy"
              v-model:value="row.key"
              :id="`env-key-${row.id}`"
              placeholder="变量名"
              aria-label="变量名"
              class="env-input font-mono"
            />
            <span
              v-if="verificationByKey.has(row.key)"
              class="env-key-result"
              :class="{ 'is-mismatched': !verificationByKey.get(row.key) }"
              role="img"
              :aria-label="verificationByKey.get(row.key) ? '验证通过' : '配置不一致'"
            >
              <Check v-if="verificationByKey.get(row.key)" :size="12" aria-hidden="true" />
              <CircleAlert v-else :size="12" aria-hidden="true" />
              <span v-if="!verificationByKey.get(row.key)">不一致</span>
            </span>
          </div>
          <div class="env-value-field">
            <a-input
              :disabled="busy"
              :id="`env-value-${row.id}`"
              v-model:value="row.value"
              placeholder="变量值"
              :aria-label="`${row.key || '新变量'}的值`"
              class="env-input font-mono"
              :type="row.visible ? 'text' : 'password'"
            />
            <a-button
              :disabled="busy"
              type="text"
              class="env-value-toggle lucide-icon-btn"
              :aria-label="row.visible ? '隐藏变量值' : '查看变量值'"
              :aria-pressed="row.visible"
              @click="row.visible = !row.visible"
            >
              <Eye v-if="!row.visible" :size="14" aria-hidden="true" />
              <EyeOff v-else :size="14" aria-hidden="true" />
            </a-button>
          </div>
          <a-tooltip title="删除变量">
            <a-button
              type="text"
              class="env-delete lucide-icon-btn"
              :aria-label="`删除变量 ${row.key || index + 1}`"
              :disabled="busy"
              @click="removeRow(index)"
            >
              <Trash2 :size="14" aria-hidden="true" />
            </a-button>
          </a-tooltip>
        </div>
      </div>
      <p v-else-if="loaded" class="env-empty">暂无环境变量</p>
    </a-spin>
    <div v-if="dirty || rows.length" class="env-footer-actions">
      <template v-if="dirty">
        <a-button :disabled="busy" @click="discardChanges">撤销更改</a-button>
        <a-button
          type="primary"
          :aria-description="saveHint"
          :title="saveHint"
          :loading="saving"
          @click="saveAgentEnv"
          >保存更改</a-button
        >
      </template>
      <a-tooltip v-else :trigger="['hover', 'focus']" :title="verifyHint">
        <a-button
          :aria-description="verifyHint"
          :loading="verifying"
          :disabled="busy"
          @click="verifyAgentEnv"
          >验证配置</a-button
        >
      </a-tooltip>
    </div>
    <span class="verification-announcement" role="status">{{ verificationSummary }}</span>
    <a-alert
      v-if="verificationError"
      class="env-verification-error"
      type="error"
      :message="verificationError"
      show-icon
    />
  </section>
</template>

<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { Check, CircleAlert, Eye, EyeOff, Plus, RefreshCw, Trash2 } from '@lucide/vue'
import { agentEnvApi } from '@/apis/agent_env_api'

const emit = defineEmits(['environment-checked'])
const saveHint = '保存后，后续命令使用新配置。已启动的进程保持原有环境。'
const verifyHint = '使用最新保存值执行验证，必要时创建或恢复环境。'

const ENV_KEY_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/
const MAX_ENV_COUNT = 200
const MAX_ENV_KEY_LENGTH = 128
const MAX_ENV_VALUE_LENGTH = 32768

const loading = ref(false)
const saving = ref(false)
const verifying = ref(false)
const verification = ref(null)
const verificationError = ref('')
let verificationRevision = 0
const rows = ref([])
const savedConfig = ref(null)
const loadError = ref('')
const busy = computed(() => loading.value || saving.value)
const loaded = computed(() => savedConfig.value !== null)
const dirty = computed(() => {
  if (!savedConfig.value) return false
  const { env } = savedConfig.value
  return (
    rows.value.length !== Object.keys(env).length ||
    rows.value.some((row) => !row.saved || row.value !== env[row.key])
  )
})
let nextRowId = 0

/** 行身份在变量名编辑、删除及键盘导航期间保持稳定。 */
function makeRow(key, value, saved) {
  return { id: ++nextRowId, key, value, saved, visible: false }
}

/** 从最近一次成功读取或保存的配置恢复编辑器，并重新遮盖值。 */
function resetRows() {
  rows.value = Object.entries(savedConfig.value?.env ?? {}).map(([key, value]) =>
    makeRow(key, value, true)
  )
}

/** 新增后直接输入变量名。 */
async function addRow() {
  const row = makeRow('', '', false)
  rows.value.push(row)
  await nextTick()
  document.getElementById(`env-key-${row.id}`)?.focus()
}

/** 删除草稿行后将焦点放到相邻行或添加入口。 */
async function removeRow(index) {
  rows.value.splice(index, 1)
  await nextTick()
  const row = rows.value[index] || rows.value[index - 1]
  document.getElementById(row ? `env-value-${row.id}` : 'env-add')?.focus()
}

/** 撤销本地修改。 */
function discardChanges() {
  resetRows()
  nextTick(() => document.getElementById('env-add')?.focus())
}

const verificationByKey = computed(
  () => new Map((verification.value?.variables || []).map(({ key, matches }) => [key, matches]))
)
const verificationSummary = computed(() => {
  if (!verification.value) return ''
  const variables = verification.value.variables
  const passed = variables.filter((variable) => variable.matches).length
  return `${passed} 项验证通过，${variables.length - passed} 项不一致`
})

function invalidateVerification() {
  verificationRevision += 1
  verification.value = null
  verificationError.value = ''
  return verificationRevision
}

watch(dirty, (changed) => {
  if (changed) invalidateVerification()
})

const validateEnv = (entries) => {
  if (entries.length > MAX_ENV_COUNT) {
    message.error(`环境变量数量上限为 ${MAX_ENV_COUNT} 个`)
    return false
  }

  const names = new Set()
  for (const [key, value] of entries) {
    if (!key || names.has(key)) {
      message.error(key ? `变量名 ${key} 重复` : '请输入变量名')
      return false
    }
    names.add(key)
    if (key.length > MAX_ENV_KEY_LENGTH) {
      message.error(`变量名长度上限为 ${MAX_ENV_KEY_LENGTH} 个字符`)
      return false
    }
    if (!ENV_KEY_PATTERN.test(key)) {
      message.error(`变量名 ${key} 格式无效`)
      return false
    }
    if (value.length > MAX_ENV_VALUE_LENGTH) {
      message.error(`变量 ${key} 的值超过长度上限`)
      return false
    }
  }
  return true
}

const loadAgentEnv = async () => {
  invalidateVerification()
  loading.value = true
  loadError.value = ''
  try {
    const res = await agentEnvApi.get()
    savedConfig.value = { env: res.env ?? {}, updatedAt: res.updated_at }
  } catch (error) {
    savedConfig.value = null
    loadError.value = error.message || '环境变量读取失败，请刷新重试'
  } finally {
    resetRows()
    loading.value = false
  }
}

const saveAgentEnv = async (event) => {
  const submitButton = event?.currentTarget
  const entries = rows.value.map((row) => [row.key.trim(), row.value])
  if (!validateEnv(entries)) return
  const env = Object.fromEntries(entries)

  saving.value = true
  invalidateVerification()
  try {
    const res = await agentEnvApi.update(env)
    savedConfig.value = { env: res.env ?? env, updatedAt: res.updated_at }
    const restoreFocus = submitButton && submitButton === submitButton.ownerDocument.activeElement
    resetRows()
    if (restoreFocus) nextTick(() => document.getElementById('env-add')?.focus())
    message.success('配置已保存，后续命令将使用新配置')
  } catch (error) {
    message.error(error.message || '环境变量保存失败')
  } finally {
    saving.value = false
  }
}

const verifyAgentEnv = async () => {
  const revision = invalidateVerification()
  verifying.value = true
  try {
    const result = await agentEnvApi.verify()
    if (revision !== verificationRevision || dirty.value) return
    if (result.updated_at !== savedConfig.value?.updatedAt) {
      verificationError.value = '配置已更新，请刷新后重新验证。'
      return
    }
    verification.value = result
  } catch (error) {
    if (revision === verificationRevision && !dirty.value) {
      verificationError.value = error.message || '生效验证失败，请检查环境状态'
    }
  } finally {
    verifying.value = false
    emit('environment-checked')
  }
}

onMounted(loadAgentEnv)
</script>

<style lang="less" scoped>
.verification-announcement {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
.env-empty {
  margin: 0;
  padding: 20px 0;
  border-top: 1px solid var(--border-surface);
  color: var(--color-text-secondary);
  text-align: center;
}
.env-editor-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 32px;
  margin-bottom: 12px;

  .settings-section-title {
    margin: 0;
  }
}
.env-editor-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.env-rows {
  border-top: 1px solid var(--border-surface);
}
.env-row {
  display: grid;
  grid-template-columns: minmax(160px, 0.85fr) minmax(120px, 1.15fr) 32px;
  align-items: center;
  gap: 12px;
  min-height: 52px;
  padding-block: 8px;
  border-bottom: 1px solid var(--border-surface);
}
.env-key-cell {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}
.env-key,
.font-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
}
.env-key {
  color: var(--color-text);
  overflow-wrap: anywhere;
}
.env-input {
  min-width: 0;
}
.env-value-field {
  position: relative;
  min-width: 0;

  .env-input {
    padding-right: 40px;
  }
}
.env-value-toggle {
  position: absolute;
  right: 2px;
  top: 50%;
  transform: translateY(-50%);
  width: 28px;
  height: 28px;
  color: var(--color-text-secondary);
}
.env-delete {
  width: 32px;
  height: 32px;
  color: var(--color-text-secondary);

  &:hover {
    color: var(--color-error-700);
    background: var(--color-error-50);
  }
}
.env-key-result {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--color-success-900);
  font-size: 12px;

  flex-shrink: 0;

  &.is-mismatched {
    color: var(--color-warning-900);
    white-space: nowrap;
  }
}
@container settings-page (max-width: 440px) {
  .env-editor-toolbar {
    align-items: flex-start;
    flex-wrap: wrap;
  }
  .env-editor-actions {
    margin-left: auto;
  }
  .env-row {
    grid-template-columns: minmax(120px, 0.9fr) minmax(100px, 1.1fr) 28px;
    gap: 8px;
  }
}
.env-footer-actions {
  display: flex;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 16px;
}
.env-verification-error {
  margin-top: 12px;
}
</style>
