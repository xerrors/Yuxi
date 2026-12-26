<template>
  <div v-if="message.type === 'human' && message.input_origin && !inputEvent" class="message-origin">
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
      inputEvent ? 'input-event' : message.type,
      customClasses,
      { 'has-attachments': message.type === 'human' && messageAttachments.length }
    ]"
  >
    <div
      v-if="message.type === 'human' && !inputEvent"
      class="message-copy-btn human-copy"
      @click="copyToClipboard(message.content)"
      :class="{ 'is-copied': isCopied }"
    >
      <Check v-if="isCopied" size="14" />
      <Copy v-else size="14" />
    </div>
    <InputEventCard
      v-if="inputEvent"
      :event="inputEvent"
      :created-at="message.created_at"
    />
    <p v-else-if="message.type === 'human'" class="message-text">
      <MentionTextRenderer
        :content="message.content"
        :display-labels="mentionDisplayLabels"
        :agents="mention?.agents || []"
      />
    </p>

    <p v-else-if="message.type === 'system'" class="message-text-system">{{ message.content }}</p>

    <!-- 助手消息 -->
    <div v-else-if="message.type === 'ai'" class="assistant-message">
      <ToolCallsGroupComponent
        v-if="!hideToolCalls && processEntries.length > 0"
        :tool-calls="validToolCalls"
        :entries="processEntries"
        :is-active="isProcessing && !parsedData.content"
      />

      <!-- 消息内容 -->
      <template v-if="message.parts?.length">
        <template v-for="(part, index) in message.parts" :key="`${message.id}:part:${index}`">
          <ReferenceAnnotatedAnswer
            v-if="part.type === 'text'"
            :content="part.text"
            :message="{ ...message, content: part.text }"
            :thread-id="threadId"
            :widgets-disabled="widgetsDisabled || isProcessing"
            :widget-action="widgetAction"
          />
          <AssistantMessageMedia
            v-else
            :part="part"
            :thread-id="threadId"
            @open-preview="emit('open-preview', $event)"
          />
        </template>
      </template>
      <ReferenceAnnotatedAnswer
        v-else-if="parsedData.content"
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

      <div v-if="message.isStoppedByUser" class="retry-hint">
        你停止生成了本次回答
        <span class="retry-link" @click="emit('retryStoppedMessage', message.id)"
          >重新编辑问题</span
        >
      </div>

      <div
        v-if="
          (message.role == 'received' || message.role == 'assistant') &&
          message.status == 'finished' &&
          showRefs
        "
      >
        <RefsComponent
          :thread-id="threadId"
          :message="message"
          :show-refs="showRefs"
          :is-latest-message="isLatestMessage"
          :sources="messageSources"
          @retry="emit('retry')"
          @openRefs="emit('openRefs', $event)"
        />
      </div>
      <!-- 错误消息 -->
    </div>

    <!-- 自定义内容 -->
    <slot></slot>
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

  <div
    v-if="showSending && message.type === 'human' && !inputEvent && message.delivery_status === 'sending'"
    class="message-sending"
    role="status"
  >
    <LoaderCircle :size="12" aria-hidden="true" />
    <span>发送中</span>
  </div>

  <ChatImageViewer :src="imagePreview.src" :alt="imagePreview.alt" @close="closeImagePreview" />
</template>

<script setup>
import { computed, ref } from 'vue'
import RefsComponent from '@/modules/session/ui/RefsComponent.vue'
import { Check, Copy, GitBranch, ArrowUpRight, LoaderCircle } from '@lucide/vue'
import ChatImageViewer from '@/shared/ui/ChatImageViewer.vue'
import ToolCallsGroupComponent from '@/modules/session/ui/ToolCallsGroupComponent.vue'
import ReferenceAnnotatedAnswer from '@/modules/session/ui/ReferenceAnnotatedAnswer.vue'
import AssistantMessageMedia from '@/modules/session/ui/AssistantMessageMedia.vue'
import InputEventCard from '@/modules/session/ui/InputEventCard.vue'
import MentionTextRenderer from '@/modules/session/ui/MentionTextRenderer.vue'
import { useAgentStore } from '@/modules/agents'
import { storeToRefs } from 'pinia'
import { MessageProcessor } from '@/modules/session/model/messageProcessor'
import { normalizeAttachmentPreviews } from '@/shared/lib/file_utils'
import { buildMentionDisplayLabels } from '@/modules/session/model/mention_utils'
import { buildInputEventPresentation } from '@/modules/session/model/inputEventPresentation'
import FileTypeIcon from '@/shared/ui/FileTypeIcon.vue'
import { normalizeToolCalls } from '@/modules/session/ui/tools/toolRegistry'

const props = defineProps({
  widgetAction: { type: Function, default: null },
  widgetsDisabled: Boolean,
  showSending: { type: Boolean, default: true },
  threadId: { type: String, default: '' },
  // 消息角色：'user'|'assistant'|'sent'|'received'
  message: {
    type: Object,
    required: true
  },
  // 是否正在处理中
  isProcessing: {
    type: Boolean,
    default: false
  },
  // 自定义类
  customClasses: {
    type: Object,
    default: () => ({})
  },
  // 是否显示推理过程
  showRefs: {
    type: [Array, Boolean],
    default: () => false
  },
  // 是否为最新消息
  isLatestMessage: {
    type: Boolean,
    default: false
  },
  hideToolCalls: {
    type: Boolean,
    default: false
  },
  mention: {
    type: Object,
    default: () => null
  }
})

const emit = defineEmits(['open-session', 'open-preview', 'retry', 'retryStoppedMessage', 'openRefs'])
const inputEvent = computed(() => buildInputEventPresentation(props.message))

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

const processEntries = computed(() => {
  const entries = []
  if (parsedData.value.reasoning_content) {
    entries.push({
      type: 'reasoning',
      key: 'reasoning',
      content: parsedData.value.reasoning_content
    })
  }
  return entries.concat(
    validToolCalls.value.map((toolCall, index) => ({
      type: 'tool',
      key: toolCall.id || `tool-${index}`,
      toolCall
    }))
  )
})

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

// 引入智能体 store
const agentStore = useAgentStore()
const { availableKnowledgeBases } = storeToRefs(agentStore)

const messageAttachments = computed(() =>
  normalizeAttachmentPreviews(props.message.extra_metadata?.attachments)
)
const messageImages = computed(() => props.message.image_urls || [])

const mentionDisplayLabels = computed(() => buildMentionDisplayLabels(props.mention || {}))

const messageSources = computed(() => {
  if (props.message.type === 'ai') {
    return MessageProcessor.extractSourcesFromMessage(props.message, availableKnowledgeBases.value)
  }
  return { knowledgeChunks: [], webSources: [] }
})

const validToolCalls = computed(() => normalizeToolCalls(props.message.tool_calls))

const parsedData = computed(() => {
  const { content, reasoningContent } = MessageProcessor.parseAssistantMessageBody(props.message)
  return {
    content,
    reasoning_content: reasoningContent
  }
})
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

  &.human,
  &.sent {
    max-width: 85%;
    color: var(--gray-1000);
    background-color: color-mix(in srgb, var(--main-100) 50%, var(--gray-50));
    align-self: flex-end;
    border-radius: 0.5rem;
    padding: 0.5rem 1rem;
  }

  &.assistant,
  &.received,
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

  &.human.has-attachments,
  &.sent.has-attachments {
    margin-bottom: 0.375rem;
  }

  &.input-event {
    width: 100%;
    align-self: flex-start;
    padding: 0;
    letter-spacing: normal;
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

  .err-msg {
    color: var(--color-error-500);
    border: 1px solid currentColor;
    padding: 0.5rem 1rem;
    border-radius: 8px;
    text-align: left;
    background: var(--color-error-50);
    margin-bottom: 10px;
    cursor: pointer;
  }

  .searching-msg {
    color: var(--gray-700);
    animation: colorPulse 1s infinite ease-in-out;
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

  .status-info {
    display: block;
    background-color: var(--gray-50);
    color: var(--gray-700);
    padding: 10px;
    border-radius: 8px;
    margin-bottom: 10px;
    font-size: 12px;
    font-family: monospace;
    max-height: 200px;
    overflow-y: auto;
  }
}

.message-sending {
  display: flex;
  align-items: center;
  align-self: flex-end;
  gap: 0.25rem;
  margin: -0.4rem 0 0.4rem;
  color: var(--gray-600);
  font-size: 12px;

  svg {
    animation: message-sending-spin 1s linear infinite;
  }
}

@keyframes message-sending-spin {
  to { transform: rotate(360deg); }
}

@media (prefers-reduced-motion: reduce) {
  .message-sending svg {
    animation: none;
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

.retry-hint {
  margin-top: 8px;
  padding: 8px 16px;
  color: var(--gray-600);
  font-size: 14px;
  text-align: left;
}

.retry-link {
  color: var(--color-info-500);
  cursor: pointer;
  margin-left: 4px;

  &:hover {
    text-decoration: underline;
  }
}

.ant-btn-icon-only {
  &:has(.anticon-stop) {
    background-color: var(--color-error-500) !important;

    &:hover {
      background-color: var(--color-error-100) !important;
    }
  }
}

@keyframes colorPulse {
  0% {
    color: var(--gray-700);
  }
  50% {
    color: var(--gray-300);
  }
  100% {
    color: var(--gray-700);
  }
}

@keyframes fadeInUp {
  from {
    opacity: 0;
    transform: translateY(10px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@keyframes rotate {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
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

.message-md {
  margin: 8px 0;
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
