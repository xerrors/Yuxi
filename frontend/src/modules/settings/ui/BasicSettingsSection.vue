<template>
  <a-spin wrapper-class-name="basic-settings-section settings-page" :spinning="saving" tip="保存中…">
    <template v-if="userStore.isSuperAdmin">
      <section class="settings-section-block">
        <h3 class="settings-section-title">默认项配置</h3>
        <section class="settings-form-panel" aria-label="默认模型配置">
          <div class="settings-form-row">
            <div class="settings-form-copy">
              <div class="settings-form-label">
                {{ items?.default_model?.des || '默认对话模型' }}
              </div>
              <p class="settings-form-description">未单独指定模型时，用于对话与内容生成。</p>
            </div>
            <div class="settings-form-control">
              <ModelSelectorComponent
                display-name="mini"
                @select-model="handleChatModelSelect"
                :model_spec="configStore.config?.default_model"
                placeholder="请选择默认模型"
              />
            </div>
          </div>
          <div v-if="assistantEnabled" class="settings-form-row">
            <div class="settings-form-copy">
              <div class="settings-form-label">助理模型</div>
              <p class="settings-form-description">所有助理共用。选定模型后，用户才能向助理发送消息。</p>
            </div>
            <div class="settings-form-control">
              <ModelSelectorComponent
                display-name="mini"
                :model_spec="configStore.config?.assistant_model || ''"
                :disabled="assistantModelSaving"
                placeholder="请选择助理模型"
                @select-model="saveAssistantModel"
              />
              <p v-if="assistantModelError" class="assistant-model-error" role="alert">{{ assistantModelError }}</p>
            </div>
          </div>
          <div class="settings-form-row">
            <div class="settings-form-copy">
              <div class="settings-form-label">{{ items?.fast_model?.des || '快速响应模型' }}</div>
              <p class="settings-form-description">用于会话标题等需要快速响应的轻量任务。</p>
            </div>
            <div class="settings-form-control">
              <ModelSelectorComponent
                display-name="mini"
                @select-model="handleFastModelSelect"
                :model_spec="configStore.config?.fast_model"
                placeholder="请选择模型"
              />
            </div>
          </div>
          <div class="settings-form-row">
            <div class="settings-form-copy">
              <div class="settings-form-label">
                {{ items?.reference_model?.des || '来源标注模型' }}
              </div>
              <p class="settings-form-description">
                建议选择非思考模型，或在模型配置中关闭思考、降低思考强度。
              </p>
            </div>
            <div class="settings-form-control">
              <ModelSelectorComponent
                display-name="mini"
                :model_spec="configStore.config?.reference_model || ''"
                clearable
                placeholder="沿用快速响应模型"
                @select-model="handleChange('reference_model', $event || '')"
              />
            </div>
          </div>
          <div class="settings-form-row">
            <div class="settings-form-copy">
              <div class="settings-form-label">
                {{ items?.embed_model?.des || '默认 Embedding 模型' }}
              </div>
              <p class="settings-form-description">将文本转为向量，用于知识库索引与检索。</p>
            </div>
            <div class="settings-form-control is-compact">
              <EmbeddingModelSelector
                display-name="mini"
                :value="configStore.config?.embed_model"
                @change="handleChange('embed_model', $event)"
              />
            </div>
          </div>
          <div class="settings-form-row">
            <div class="settings-form-copy">
              <div class="settings-form-label">
                {{ items?.reranker?.des || '默认 Re-Ranker 模型' }}
              </div>
              <p class="settings-form-description">对检索结果重排序，优先呈现更相关的内容。</p>
            </div>
            <div class="settings-form-control is-compact">
              <RerankModelSelector
                display-name="mini"
                :value="configStore.config?.reranker"
                @change="handleChange('reranker', $event)"
              />
            </div>
          </div>
        </section>
      </section>

      <section class="settings-section-block">
        <h3 class="settings-section-title">协作限制</h3>
        <section class="settings-form-panel">
          <div class="settings-form-row">
            <div class="settings-form-copy">
              <label class="settings-form-label" for="max-cooperation-depth">最大协作深度</label>
              <p class="settings-form-description" id="cooperation-depth-help">
                根对话为第 0 层，默认允许 {{ DEFAULT_COOPERATION_DEPTH }} 层协作。设为 0 可关闭新增子会话。
              </p>
            </div>
            <div class="settings-form-control is-number">
              <a-input-number
                id="max-cooperation-depth"
                aria-describedby="cooperation-depth-help"
                :value="configStore.config?.max_cooperation_depth ?? DEFAULT_COOPERATION_DEPTH"
                :disabled="saving"
                :min="0"
                :precision="0"
                @change="handleCooperationDepthChange"
              />
            </div>
          </div>
          <div class="settings-form-row">
            <div class="settings-form-copy">
              <label class="settings-form-label" for="max-cooperation-concurrency">协作树并发执行上限</label>
              <p class="settings-form-description" id="cooperation-concurrency-help">
                每棵协作树（含根会话）默认可同时执行 {{ DEFAULT_COOPERATION_CONCURRENCY }} 个任务，最多可设为 {{ MAX_COOPERATION_CONCURRENCY }}。
                排队与等待中的任务不占名额。
              </p>
            </div>
            <div class="settings-form-control is-number">
              <a-input-number
                id="max-cooperation-concurrency"
                aria-describedby="cooperation-concurrency-help"
                :value="configStore.config?.max_cooperation_concurrency ?? DEFAULT_COOPERATION_CONCURRENCY"
                :disabled="saving"
                :min="1"
                :max="MAX_COOPERATION_CONCURRENCY"
                :precision="0"
                @change="handleCooperationConcurrencyChange"
              />
            </div>
          </div>
        </section>
      </section>

    </template>
  </a-spin>
</template>

<script setup>
import { message } from 'ant-design-vue'
import { computed, inject, ref } from 'vue'
import { useConfigStore } from '@/modules/settings/model/config'
import {
  COOPERATION_CONCURRENCY_KEY,
  COOPERATION_DEPTH_KEY,
  MAX_COOPERATION_CONCURRENCY,
  applyCooperationConcurrency,
  applyCooperationDepth
} from '@/modules/settings/model/cooperationDepth'
import { useUserStore } from '@/modules/identity'
import ModelSelectorComponent from '@/modules/agents/ui/ModelSelectorComponent.vue'
import EmbeddingModelSelector from '@/modules/settings/ui/EmbeddingModelSelector.vue'
import RerankModelSelector from '@/modules/settings/ui/RerankModelSelector.vue'

const DEFAULT_COOPERATION_DEPTH = 1
const DEFAULT_COOPERATION_CONCURRENCY = 12

const configStore = useConfigStore()
const userStore = useUserStore()
const { enabled: assistantEnabled } = inject('assistantNavigation', { enabled: ref(false) })
const assistantModelSaving = ref(false)
const assistantModelError = ref('')

/** 保存后以服务端配置刷新选择，不用乐观值代替最终结果。 */
async function saveAssistantModel(spec) {
  assistantModelSaving.value = true
  assistantModelError.value = ''
  try {
    await configStore.setConfigValue('assistant_model', spec || '')
  } catch (error) {
    assistantModelError.value = error.message || '助理模型保存失败，请重试。'
  } finally {
    assistantModelSaving.value = false
  }
}

const items = computed(() => configStore.config?._config_items || {})
const saving = ref(false)
const handleChange = async (key, value) => {
  if (saving.value) return
  saving.value = true
  try {
    await configStore.setConfigValue(key, value)
  } catch (error) {
    message.error(error.message || '保存设置失败')
  } finally {
    saving.value = false
  }
}

/** 只提交完整的非负整数，清空输入不会修改已保存的限制。 */
const handleCooperationDepthChange = (value) => {
  applyCooperationDepth(value, (depth) => handleChange(COOPERATION_DEPTH_KEY, depth))
}

/** 只提交配置范围内的整数，清空输入不会修改已保存的上限。 */
const handleCooperationConcurrencyChange = (value) => {
  applyCooperationConcurrency(value, (limit) => handleChange(COOPERATION_CONCURRENCY_KEY, limit))
}

const handleChatModelSelect = (spec) => {
  if (typeof spec === 'string' && spec) {
    handleChange('default_model', spec)
  }
}

const handleFastModelSelect = (spec) => {
  if (typeof spec === 'string' && spec) {
    handleChange('fast_model', spec)
  }
}
</script>

<style scoped>
.assistant-model-error { margin: 6px 0 0; color: var(--color-error-700); font-size: 12px; }
</style>
