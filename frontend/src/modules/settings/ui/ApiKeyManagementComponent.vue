<template>
  <div class="apikey-management settings-page">
    <!-- 头部区域 -->
    <div class="settings-header">
      <div class="settings-header-copy">
        <h2 class="settings-section-title">API Key 管理</h2>
        <p class="settings-section-description">
          用于外部系统调用 Agent 对话或知识库查询接口。密钥仅显示一次，请妥善保管。
        </p>
      </div>
      <div class="settings-header-actions">
        <a-button
          @click="handleRefresh"
          :loading="refreshing"
          title="刷新 API Key 列表"
          aria-label="刷新 API Key 列表"
          class="yuxi-refresh-button lucide-icon-btn"
        >
          <template #icon><RefreshCw :size="16" :class="{ 'yuxi-rotate': refreshing }" /></template>
        </a-button>
        <a-button type="primary" @click="openForm()" class="lucide-icon-btn">
          <Plus :size="14" />
          创建 API Key
        </a-button>
      </div>
    </div>

    <!-- 主内容区域 -->
    <div class="settings-management-content">
      <a-spin :spinning="loading">
        <div v-if="error" class="settings-error">
          <a-alert type="error" :message="error" show-icon />
        </div>

        <template v-if="apiKeys.length > 0">
          <div class="settings-table-wrapper">
            <a-table
              :dataSource="apiKeys"
              :columns="columns"
              :rowKey="(record) => record.id"
              :pagination="false"
              :scroll="{ x: 1040 }"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'name'">
                  <div class="settings-table-title">
                    <KeyIcon :size="15" class="settings-table-icon" />
                    <span class="settings-table-name" :title="record.name">{{ record.name }}</span>
                  </div>
                </template>
                <template v-if="column.key === 'prefix'">
                  <code class="code-badge">{{ record.key_prefix }}****</code>
                </template>
                <template v-if="column.key === 'access'">
                  <span>{{ accessLevelLabel(record.access_level) }}</span>
                </template>
                <template v-if="column.key === 'app'">
                  <span class="time-text">{{
                    record.app_id || (record.access_level === 'knowledge' ? '未设置' : '本人身份')
                  }}</span>
                </template>
                <template v-if="column.key === 'status'">
                  <div class="status-cell">
                    <a-switch
                      :checked="record.is_enabled"
                      :aria-label="`启用 API Key ${record.name}`"
                      size="small"
                      @change="toggleEnabled(record)"
                    />
                  </div>
                </template>
                <template v-if="column.key === 'lastUsed'">
                  <span class="time-text">{{ formatTime(record.last_used_at) }}</span>
                </template>
                <template v-if="column.key === 'expiresAt'">
                  <span class="time-text">{{ record.expires_at || '永不过期' }}</span>
                </template>
                <template v-if="column.key === 'action'">
                  <a-tooltip title="调整权限和来源">
                    <a-button
                      type="text"
                      size="small"
                      class="yuxi-table-action lucide-icon-btn"
                      :aria-label="`调整 ${record.name} 的权限和来源`"
                      @click="openForm(record)"
                    >
                      <Pencil :size="14" />
                    </a-button>
                  </a-tooltip>
                  <a-popconfirm
                    title="确定要删除此 API Key 吗？此操作不可恢复。"
                    @confirm="deleteKey(record)"
                    ok-text="确定"
                    cancel-text="取消"
                  >
                    <a-tooltip title="删除 API Key">
                      <a-button
                        type="text"
                        size="small"
                        danger
                        class="yuxi-table-action lucide-icon-btn"
                        :aria-label="`删除 API Key ${record.name}`"
                      >
                        <Trash2 :size="14" />
                      </a-button>
                    </a-tooltip>
                  </a-popconfirm>
                </template>
              </template>
            </a-table>
          </div>
        </template>

        <div v-else-if="!error" class="settings-empty">
          <a-empty description="暂无 API Key，点击上方按钮创建一个" />
        </div>
      </a-spin>
    </div>

    <a-modal
      v-if="form"
      v-model:open="form.open"
      :title="form.key ? '调整 API Key 权限' : '创建 API Key'"
      :ok-text="form.key ? '保存' : '创建'"
      cancel-text="取消"
      :confirm-loading="form.saving"
      :cancel-button-props="{ disabled: form.saving }"
      :closable="!form.saving"
      :keyboard="!form.saving"
      :mask-closable="!form.saving"
      @ok="submitForm"
      @cancel="clearCreateRequest(form)"
    >
      <a-form layout="vertical" :model="form" :disabled="form.saving">
        <a-form-item v-if="!form.key" label="名称" required>
          <a-input v-model:value="form.name" placeholder="如：生产环境API" />
        </a-form-item>
        <a-alert
          v-if="editScopeChanged"
          type="warning"
          :message="
            appId
              ? `保存后切换到 APP「${appId}」的终端用户资源`
              : '保存后切换到 Key 所属用户的本人资源'
          "
          :description="`当前身份：${form.key.app_id ? `APP「${form.key.app_id}」终端用户` : '本人'}。切换立即改变此 Key 可访问的会话和工作区范围，不移动历史数据。`"
          show-icon
          class="scope-notice"
        />
        <a-form-item label="访问权限" required>
          <a-select v-model:value="form.access_level">
            <a-select-option value="agents">仅 Agents Public API</a-select-option>
            <a-select-option value="knowledge">仅 Knowledge Public API</a-select-option>
            <a-select-option value="full">完整访问（含产品内接口）</a-select-option>
          </a-select>
        </a-form-item>
        <a-form-item v-if="form.access_level !== 'knowledge'" label="资源身份" required>
          <a-radio-group v-model:value="form.identity_scope" aria-label="资源身份">
            <a-radio value="self">本人身份</a-radio>
            <a-radio value="app">APP 终端用户身份</a-radio>
          </a-radio-group>
        </a-form-item>
        <a-form-item
          v-if="showAppId"
          label="APP 标识"
          :required="form.access_level !== 'knowledge'"
        >
          <a-input
            v-model:value="form.app_id"
            :maxlength="64"
            placeholder="如：customer-service"
          />
        </a-form-item>
        <a-alert
          v-if="form.access_level === 'agents'"
          type="info"
          :message="
            form.identity_scope === 'self'
              ? '可访问本人已有的可见会话和工作区，并通过 Agent 使用已授权工具；不限于此 Key 新建的会话，也不是只读凭据。'
              : '会话和工作区属于 APP 的独立终端用户；未声明终端用户时使用该 APP 的默认终端用户。'
          "
          show-icon
          class="scope-notice"
        />
        <a-alert
          v-if="form.access_level === 'full'"
          type="warning"
          :message="form.key ? '完整访问允许这把 Key 调用产品内接口，保存后立即生效。' : '完整访问允许这把 Key 调用产品内接口。'"
          show-icon
        />
        <a-form-item v-if="!form.key" label="过期时间">
          <a-date-picker
            v-model:value="form.expires_at"
            show-time
            placeholder="留空表示永不过期"
            style="width: 100%"
          />
        </a-form-item>
      </a-form>
    </a-modal>

    <!-- 密钥显示 Modal (创建后一次性显示) -->
    <a-modal
      :open="Boolean(createdSecret)"
      title="API Key 已创建"
      :closable="true"
      @cancel="createdSecret = ''"
      :footer="null"
      width="520px"
    >
      <div class="secret-display">
        <a-alert
          type="warning"
          message="请立即复制密钥，关闭后将无法再次查看完整密钥"
          show-icon
          class="secret-alert"
        />
        <div class="secret-value-container">
          <code class="secret-value">{{ createdSecret }}</code>
          <a-button type="primary" @click="copySecret" class="copy-btn lucide-icon-btn">
            <Copy :size="14" />
            复制
          </a-button>
        </div>
      </div>
    </a-modal>
  </div>
</template>

<script setup>
import { computed, ref, onBeforeUnmount, onMounted } from 'vue'
import { message } from 'ant-design-vue'
import { Plus, RefreshCw, Trash2, Copy, Pencil, Key as KeyIcon } from '@lucide/vue'
import { apikeyApi } from '@/apis/apikey_api'
import { copyTextToClipboard } from '@/shared/lib/clipboard'

const loading = ref(false)
const refreshing = ref(false)
const error = ref(null)
const apiKeys = ref([])

const form = ref(null)
const createdSecret = ref('')
const CREATE_REQUEST_STORAGE_KEY = 'yuxi_pending_api_key_request_id'

const columns = [
  { title: '名称', dataIndex: 'name', key: 'name', width: 180 },
  { title: '前缀', dataIndex: 'key_prefix', key: 'prefix', width: 140 },
  { title: '权限', dataIndex: 'access_level', key: 'access', width: 130 },
  { title: '身份 / APP', dataIndex: 'app_id', key: 'app', width: 150 },
  { title: '状态', dataIndex: 'is_enabled', key: 'status', width: 80 },
  { title: '最后使用', dataIndex: 'last_used_at', key: 'lastUsed', width: 140 },
  { title: '过期时间', dataIndex: 'expires_at', key: 'expiresAt', width: 130 },
  { title: '操作', key: 'action', width: 90, align: 'center' }
]

const showAppId = computed(() =>
  form.value.access_level === 'knowledge' || form.value.identity_scope === 'app'
)
// 切回本人身份必须提交 null，省略 app_id 会保留原来的 APP 绑定。
const appId = computed(() => showAppId.value ? form.value.app_id || null : null)
const editScopeChanged = computed(() =>
  form.value.key && form.value.access_level !== 'knowledge' && appId.value !== form.value.key.app_id
)
const APP_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]*$/

const accessLevelLabel = (level) => ({
  agents: '仅 Agents API',
  knowledge: '仅 Knowledge Public API',
  full: '完整访问'
}[level] || level)

const validAppId = (appId, required) => {
  if (!appId) return !required
  return appId.length <= 64 && APP_ID_PATTERN.test(appId)
}

const formatTime = (timeStr) => {
  if (!timeStr) return '-'
  const date = new Date(timeStr)
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit'
  })
}

let listRequestId = 0
const loadApiKeys = async () => {
  const request = ++listRequestId
  loading.value = true
  error.value = null
  try {
    const res = await apikeyApi.list()
    if (request !== listRequestId) return false
    apiKeys.value = res.api_keys || []
    return true
  } catch (e) {
    if (request !== listRequestId) return false
    error.value = e.message || '加载失败'
    return false
  } finally {
    if (request === listRequestId) loading.value = false
  }
}

// 刷新 API Key 列表
const handleRefresh = async () => {
  if (refreshing.value) return
  refreshing.value = true
  try {
    if (await loadApiKeys()) message.success('刷新成功')
  } finally {
    refreshing.value = false
  }
}

/** 创建失败后重试同一次请求。编辑现有 Key 不读写创建请求 ID。 */
function getCreateRequestId() {
  const pending = sessionStorage.getItem(CREATE_REQUEST_STORAGE_KEY)
  if (pending) return pending
  const id = Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), (byte) =>
    byte.toString(16).padStart(2, '0')
  ).join('')
  sessionStorage.setItem(CREATE_REQUEST_STORAGE_KEY, id)
  return id
}

function clearCreateRequest(draft) {
  if (draft.requestId && sessionStorage.getItem(CREATE_REQUEST_STORAGE_KEY) === draft.requestId) {
    sessionStorage.removeItem(CREATE_REQUEST_STORAGE_KEY)
  }
}

function openForm(key = null) {
  // 密钥只展示一次，必须等当前表单和密钥弹窗都关闭才能开启下一次操作。
  if (form.value?.open || createdSecret.value) return
  form.value = {
    key,
    open: true,
    saving: false,
    name: '',
    expires_at: null,
    access_level: key?.access_level || 'agents',
    identity_scope: key?.app_id ? 'app' : 'self',
    app_id: key?.app_id || '',
    requestId: key ? null : getCreateRequestId()
  }
}

async function submitForm() {
  const draft = form.value
  if (!draft?.open || draft.saving) return
  if (!draft.key && !draft.name.trim()) {
    message.error('请输入名称')
    return
  }
  if (!validAppId(appId.value, draft.access_level !== 'knowledge' && draft.identity_scope === 'app')) {
    message.error('来源须为 1–64 位字母、数字、点、下划线、冒号或短横线，且以字母或数字开头')
    return
  }

  draft.saving = true
  try {
    const data = { access_level: draft.access_level, app_id: appId.value }
    if (draft.key) {
      await apikeyApi.update(draft.key.id, data)
      if (form.value !== draft) return
      message.success('权限已更新')
    } else {
      data.name = draft.name
      data.request_id = draft.requestId
      if (draft.expires_at) data.expires_at = draft.expires_at.format('YYYY-MM-DDTHH:mm:ss')
      const res = await apikeyApi.create(data)
      if (form.value !== draft) return
      clearCreateRequest(draft)
      createdSecret.value = res.secret
    }
    draft.open = false
    await loadApiKeys()
  } catch (e) {
    if (form.value === draft) message.error(e.message || (draft.key ? '更新失败' : '创建失败'))
  } finally {
    draft.saving = false
  }
}

const copySecret = async () => {
  try {
    await copyTextToClipboard(createdSecret.value)
    message.success('已复制到剪贴板')
  } catch {
    message.error('复制失败')
  }
}

const toggleEnabled = async (key) => {
  try {
    await apikeyApi.update(key.id, { is_enabled: !key.is_enabled })
    message.success(key.is_enabled ? '已禁用' : '已启用')
    await loadApiKeys()
  } catch (e) {
    message.error(e.message || '操作失败')
  }
}

const deleteKey = async (key) => {
  try {
    await apikeyApi.delete(key.id)
    message.success('删除成功')
    await loadApiKeys()
  } catch (e) {
    message.error(e.message || '删除失败')
  }
}

onMounted(loadApiKeys)
onBeforeUnmount(() => {
  listRequestId += 1
  // 设置页已关闭时无法展示新密钥，保留请求 ID 供下次重试。
  form.value = null
})
</script>

<style lang="less" scoped>
.scope-notice {
  margin-bottom: 16px;
}

.apikey-management {
  .code-badge {
    font-family: 'JetBrains Mono', 'Fira Code', 'Menlo', monospace;
    font-size: 12px;
    color: var(--gray-700);
    background: var(--gray-50);
    border: 1px solid var(--gray-200);
    border-radius: 4px;
    padding: 2px 6px;
    letter-spacing: 0.5px;
  }

  .status-cell {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }

  .time-text {
    color: var(--gray-500);
    font-size: 12px;
  }
}

.secret-display {
  .secret-alert {
    margin-bottom: 16px;
  }

  .secret-value-container {
    display: flex;
    gap: 8px;
    align-items: stretch;

    .secret-value {
      flex: 1;
      font-family: 'Monaco', 'Consolas', monospace;
      font-size: 13px;
      background: var(--gray-100);
      border: 1px solid var(--gray-200);
      border-radius: 6px;
      padding: 12px;
      word-break: break-all;
      color: var(--gray-900);
    }

    .copy-btn {
      flex-shrink: 0;
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
  }
}
</style>
