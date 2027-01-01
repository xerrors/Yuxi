<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import { BookOpen, Plus, RefreshCw } from '@lucide/vue'
import { agentApi } from '@/apis/agent_api'
import { skillApi } from '@/apis/skill_api'
import { createAsyncPanel } from '@/shared/lib/asyncPanel'

const MarkdownPreview = createAsyncPanel(() => import('@/modules/workspace/ui/MarkdownPreview.vue'))

const props = defineProps({
  agentSlug: { type: String, required: true },
  setBusy: { type: Function, required: true },
  disabled: { type: Boolean, default: false }
})
const emit = defineEmits(['navigate'])
const binding = ref(null)
const content = ref('')
const loading = ref(true)
const saving = ref(false)
const error = ref('')
const fileInput = ref(null)
let disposed = false

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await agentApi.getAgentBoundSkill(props.agentSlug)
    if (disposed) return
    binding.value = data
    content.value = ''
    if (data?.skill) {
      const result = await skillApi.getSkillFile(data.skill.slug, 'SKILL.md')
      if (!disposed) content.value = result.data.content
    }
  } catch (cause) {
    error.value = cause.message || '加载专属 Skill 失败'
  } finally {
    loading.value = false
  }
}

const create = () => saveBinding()
const upload = (file) => saveBinding(file)

/** 创建与导入共用一把锁，编辑器已关闭时不再用新身份读取旧绑定。 */
async function saveBinding(file) {
  if (disposed || props.disabled || saving.value) return
  // 权限变化可能卸载子组件，父表单仍要等这次写请求结束。卸载后的 emit 不会送达。
  const setBusy = props.setBusy
  saving.value = true
  setBusy(true)
  try {
    if (file) await agentApi.uploadAgentBoundSkill(props.agentSlug, file)
    else await agentApi.createAgentBoundSkill(props.agentSlug)
    if (disposed) return
    await load()
    if (!disposed) message.success(file ? '专属 Skill 已导入' : '已创建操作指南')
  } catch (cause) {
    if (!disposed) message.error(cause.message || (file ? '上传失败，请刷新后重试' : '创建失败'))
  } finally {
    saving.value = false
    setBusy(false)
  }
}

function selectPackage(event) {
  if (props.disabled || saving.value) return
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file) return
  if (!file.name.toLowerCase().endsWith('.zip') || file.size > 10 * 1024 * 1024) {
    message.error('请选择不超过 10 MiB 的 ZIP 文件')
    return
  }
  upload(file)
}

function openDetail() {
  if (props.disabled || saving.value || loading.value || !binding.value?.skill) return
  emit('navigate', {
    name: 'ExtensionSkillDetail',
    params: { slug: binding.value.skill.slug },
    query: { agent: props.agentSlug }
  })
}

onMounted(load)
onBeforeUnmount(() => { disposed = true })
</script>

<template>
  <section class="bound-skill-panel">
    <header class="bound-skill-header">
      <div>
        <h2>专属 Skill</h2>
        <p>操作流程与资源，运行时自动加载。</p>
      </div>
      <div v-if="binding?.skill && !error" class="header-actions">
        <a-button type="text" :disabled="disabled || saving || loading" @click="load">
          <template #icon><RefreshCw :size="14" /></template>
          刷新
        </a-button>
        <a-button :disabled="disabled || saving || loading" @click="openDetail">{{ binding.can_manage ? '编辑 Skill' : '查看文件' }}</a-button>
      </div>
    </header>
    <div v-if="loading" class="skill-loading"><a-spin aria-label="加载专属 Skill" /></div>
    <a-alert v-else-if="error" type="error" :message="error" show-icon>
      <template #action><a-button size="small" @click="load">重试</a-button></template>
    </a-alert>
    <template v-else>
      <div v-if="binding?.skill" class="bound-skill-preview" aria-label="专属 Skill 内容预览">
        <div class="preview-content"><MarkdownPreview :content="content" compact /></div>
      </div>
      <div v-else class="skill-empty">
        <BookOpen :size="28" :stroke-width="1.4" class="empty-icon" aria-hidden="true" />
        <p>尚未添加专属 Skill</p>
        <div v-if="binding?.can_manage" class="empty-actions">
          <a-button :loading="saving" :disabled="disabled" @click="create">
            <template #icon><Plus :size="14" /></template>
            创建 Skill
          </a-button>
          <a-button type="text" :disabled="disabled || saving" @click="fileInput.click()">导入 ZIP</a-button>
        </div>
      </div>
      <input v-if="binding?.can_manage && !binding.skill" ref="fileInput" type="file" accept=".zip" :disabled="disabled || saving" hidden @change="selectPackage" />
    </template>
  </section>
</template>

<style scoped lang="less">
.bound-skill-panel {
  display: flex;
  flex-direction: column;
  gap: 24px;
}
.bound-skill-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
h2 {
  margin: 0 0 6px;
  font-size: 16px;
  font-weight: 600;
  color: var(--color-text);
}
p {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--color-text-secondary);
}
.header-actions,
.empty-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
:deep(.ant-btn) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  font-size: 13px;
  box-shadow: none;
}
.skill-loading {
  padding: 64px 0;
  text-align: center;
}
.skill-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 56px 16px 64px;
  border-top: 1px solid var(--gray-100);

  .empty-icon {
    margin-bottom: 16px;
    color: var(--gray-400);
  }
  .empty-actions {
    margin-top: 20px;
  }
}
.bound-skill-preview {
  overflow-wrap: anywhere;
}
@media (max-width: 600px) {
  .bound-skill-header {
    align-items: flex-start;
    flex-wrap: wrap;
  }
}
</style>
