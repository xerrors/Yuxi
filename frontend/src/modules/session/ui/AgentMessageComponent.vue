<template>
  <div v-if="message.type === 'human' && message.input_origin" class="message-origin">
    <component
      :is="message.input_origin.target ? 'button' : 'span'"
      :type="message.input_origin.target ? 'button' : undefined"
      class="message-origin-label"
      :title="message.input_origin.label"
      @click="message.input_origin.target && emit('open-session', message.input_origin.target)"
    >
      <GitBranch :size="13" aria-hidden="true" />
      <span>由 {{ message.input_origin.label }} 创建</span>
      <ArrowUpRight v-if="message.input_origin.target" :size="12" aria-hidden="true" />
    </component>
  </div>
  <div v-if="message.type === 'human' && messageImages.length" class="message-image">
    <img
      v-for="(image, index) in messageImages"
      :key="index"
      :src="image"
      alt="用户上传的图片"
      @click="openImagePreview(image, '用户上传的图片')"
    />
  </div>
  <div
    class="message-box"
    :class="[
      message.type,
      { 'has-attachments': message.type === 'human' && messageAttachments.length }
    ]"
  >
    <!-- 用户消息 -->
    <div
      v-if="message.type === 'human'"
      class="message-copy-btn human-copy"
      @click="copyToClipboard(message.content)"
      :class="{ 'is-copied': isCopied }"
    >
      <Check v-if="isCopied" size="14" />
      <Copy v-else size="14" />
    </div>
    <p v-if="message.type === 'human'" class="message-text">
      <MentionTextRenderer
        :content="message.content"
        :display-labels="mentionDisplayLabels"
        :agents="mention?.agents || []"
      />
    </p>

    <p v-else-if="message.type === 'system'" class="message-text-system">{{ message.content }}</p>

    <!-- 助手消息 -->
    <div v-else-if="message.type === 'ai'" class="assistant-message">
      <!-- 消息内容 -->
      <ReferenceAnnotatedAnswer
        v-if="messageContent"
        :key="message.id"
        :content="message.content"
        :message="message"
        :thread-id="threadId"
        :widgets-disabled="widgetsDisabled || isProcessing"
        :widget-action="widgetAction"
      />

      <!-- 错误提示块 -->
      <div v-if="displayError" class="error-hint">
        <span v-if="getErrorMessage">{{ getErrorMessage }}</span>
        <span v-else-if="message.error_type === 'interrupted'">回答生成已中断</span>
        <span v-else-if="message.error_type === 'unexpect'">生成过程中出现异常</span>
        <span v-else>{{ message.error_type || '未知错误' }}</span>
      </div>
    </div>
  </div>

  <div
    v-if="message.type === 'human' && messageAttachments.length"
    class="human-message-attachments"
  >
    <div
      v-for="attachment in messageAttachments"
      :key="attachment.fileId"
      class="message-attachment-file"
    >
      <div class="message-attachment-icon">
        <FileTypeIcon :name="attachment.name" :size="18" />
      </div>
      <div class="message-attachment-body">
        <div class="message-attachment-name" :title="attachment.name">
          {{ attachment.name }}
        </div>
        <div class="message-attachment-meta">{{ attachment.meta }}</div>
      </div>
    </div>
  </div>

  <ChatImageViewer :src="imagePreview.src" :alt="imagePreview.alt" @close="closeImagePreview" />
</template>

<script setup>
import { computed, ref } from 'vue'
import { Check, Copy, GitBranch, ArrowUpRight } from '@lucide/vue'
import ChatImageViewer from '@/shared/ui/ChatImageViewer.vue'
import ReferenceAnnotatedAnswer from '@/modules/session/ui/ReferenceAnnotatedAnswer.vue'
import MentionTextRenderer from '@/modules/session/ui/MentionTextRenderer.vue'
import { MessageProcessor } from '@/modules/session/model/messageProcessor'
import { normalizeAttachmentPreviews } from '@/shared/lib/file_utils'
import { buildMentionDisplayLabels } from '@/modules/session/model/mention_utils'
import FileTypeIcon from '@/shared/ui/FileTypeIcon.vue'

const props = defineProps({
  widgetAction: { type: Function, default: null },
  widgetsDisabled: Boolean,
  threadId: { type: String, default: '' },
  message: {
    type: Object,
    required: true
  },
  // 是否正在处理中
  isProcessing: {
    type: Boolean,
    default: false
  },
  mention: {
    type: Object,
    default: () => null
  }
})

const emit = defineEmits(['open-session'])

// 图片全屏预览
const imagePreview = ref({ src: '', alt: '' })

const openImagePreview = (src, alt = '') => {
  if (!src) return
  imagePreview.value = { src, alt }
}

const closeImagePreview = () => {
  imagePreview.value = { src: '', alt: '' }
}

// 复制状态
const isCopied = ref(false)

const copyToClipboard = async (text) => {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      // 降级处理：使用传统的 execCommand 方法
      const textArea = document.createElement('textarea')
      textArea.value = text
      textArea.style.position = 'fixed'
      textArea.style.left = '-999999px'
      textArea.style.top = '-999999px'
      document.body.appendChild(textArea)
      textArea.focus()
      textArea.select()
      const successful = document.execCommand('copy')
      document.body.removeChild(textArea)
      if (!successful) throw new Error('execCommand failed')
    }
    isCopied.value = true
    setTimeout(() => {
      isCopied.value = false
    }, 2000)
  } catch (err) {
    console.error('Failed to copy: ', err)
  }
}

// 错误消息处理
const displayError = computed(() => {
  return !!(props.message.error_type || props.message.extra_metadata?.error_type ||
    props.message.execution_status === 'failed' ||
    (props.message.execution_status === 'incomplete' && props.message.extra_metadata?.waiting_kind !== 'cooperation'))
})

const getErrorMessage = computed(() => {
  // 优先使用直接的 error_message 字段
  if (props.message.error_message) {
    return props.message.error_message
  }

  // 其次从 extra_metadata 中获取具体的错误信息
  if (props.message.extra_metadata?.error_message) {
    return props.message.extra_metadata.error_message
  }

  if (props.message.execution_status === 'incomplete') return '回答生成已中断'
  if (props.message.execution_status === 'failed') return '生成过程中出现异常'

  // 对于已知的错误类型，返回默认提示
  switch (props.message.error_type) {
    case 'interrupted':
      return '回答生成已中断'
    case 'unexpect':
      return '生成过程中出现异常'
    case 'agent_error':
      return '智能体获取失败'
    default:
      return null
  }
})

const messageAttachments = computed(() =>
  normalizeAttachmentPreviews(props.message.extra_metadata?.attachments)
)
const messageImages = computed(() => props.message.image_urls || [])

const mentionDisplayLabels = computed(() => buildMentionDisplayLabels(props.mention || {}))

const messageContent = computed(() => MessageProcessor.parseAssistantMessageBody(props.message).content)
</script>

<style lang="less" scoped>
.message-box {
  display: inline-block;
  border-radius: 1.5rem;
  margin: 0.8rem 0;
  padding: 0.625rem 1.25rem;
  user-select: text;
  word-break: break-word;
  word-wrap: break-word;
  font-size: 14px;
  line-height: 24px;
  box-sizing: border-box;
  color: var(--gray-10000);
  max-width: 100%;
  position: relative;
  letter-spacing: 0.25px;

  &.human {
    max-width: 85%;
    color: var(--gray-1000);
    background-color: color-mix(in srgb, var(--main-100) 50%, var(--gray-50));
    align-self: flex-end;
    border-radius: 0.5rem;
    padding: 0.5rem 1rem;
  }

  &.ai {
    color: initial;
    width: 100%;
    text-align: left;
    margin: 0;
    padding: 0px;
    background-color: transparent;
    border-radius: 0;
  }

  .message-text {
    max-width: 100%;
    margin-bottom: 0;
    white-space: pre-line;
  }

  &.human.has-attachments {
    margin-bottom: 0.375rem;
  }

  .message-copy-btn {
    cursor: pointer;
    color: var(--gray-400);
    transition: all 0.2s ease;
    display: flex;
    align-items: center;
    justify-content: center;
    opacity: 0;
    flex-shrink: 0;

    &:hover {
      color: var(--main-color);
    }

    &.is-copied {
      color: var(--color-success-500);
      opacity: 1;
    }

    &.human-copy {
      position: absolute;
      left: -28px;
      bottom: 8px;
    }
  }

  &:hover {
    .message-copy-btn {
      opacity: 1;
    }
  }

  .message-text-system {
    max-width: 100%;
    margin-bottom: 0;
    white-space: pre-line;
    color: var(--gray-600);
    font-style: italic;
    font-size: 14px;
    padding: 8px 12px;
    background-color: var(--gray-50);
    border-left: 3px solid var(--gray-300);
    border-radius: 4px;
  }

  .assistant-message {
    width: 100%;
  }

  .error-hint {
    margin: 10px 0;
    padding: 8px 16px;
    border-radius: 8px;
    font-size: 14px;
    display: flex;
    align-items: center;
    gap: 8px;
    background-color: var(--color-error-50);
    color: var(--color-error-500);
    span {
      line-height: 1.5;
    }
  }
}

.human-message-attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  justify-content: flex-end;
  align-self: flex-end;
  max-width: 95%;
  margin-bottom: 0.8rem;
}

.message-attachment-file {
  width: 220px;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 0.625rem;
  padding: 0.625rem 0.75rem;
  border: 1px solid var(--gray-200);
  border-radius: 0.625rem;
  background: var(--gray-0);
  box-shadow: 0 1px 2px var(--shadow-1);
}

.message-attachment-icon {
  width: 2rem;
  height: 2rem;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  border-radius: 0.5rem;
  color: var(--main-color);
  background: var(--main-50);
}

:global(:root.dark .message-attachment-file) {
  border-color: transparent;
  box-shadow: none;
}

.message-attachment-body {
  min-width: 0;
  flex: 1;
}

.message-attachment-name {
  overflow: hidden;
  color: var(--gray-900);
  font-size: 0.875rem;
  line-height: 1.25rem;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.message-attachment-meta {
  margin-top: 0.125rem;
  color: var(--gray-500);
  font-size: 0.75rem;
  line-height: 1rem;
}

// 多模态消息样式
.message-image {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  align-items: flex-start;
  gap: 6px;
  margin-left: auto;

  img {
    max-width: 100%;
    max-height: 200px;
    object-fit: contain;
    cursor: pointer;
    border-radius: 12px;
    border: 1px solid var(--gray-200);
  }
}
</style>

<style scoped lang="less">
.message-origin { display: flex; justify-content: flex-end; margin: 4px 0 6px; }
.message-origin-label {
  display: inline-flex; align-items: center; gap: 5px; max-width: 100%;
  padding: 2px 0; border: 0; background: transparent; color: var(--color-text-secondary);
  font: inherit; font-size: 12px; line-height: 1.5; text-align: left;
  span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  svg { flex-shrink: 0; }
}
button.message-origin-label {
  cursor: pointer;
  &:hover { color: var(--color-text); }
  &:focus-visible { outline: 2px solid var(--main-300); outline-offset: 2px; border-radius: 3px; }
}
</style>
