<template>
  <p v-if="invalidRemote" class="media-status" role="alert">媒体链接无效。</p>
  <section v-else class="assistant-message-media" :class="{ 'menu-open': menuOpen, 'is-downloading': downloading }" :data-media-type="part.type" :title="part.name" :aria-label="part.name" :aria-busy="loading || downloading">
    <button
      v-if="part.type === 'file'"
      type="button"
      class="assistant-file-card"
      :aria-label="`预览文件 ${part.name}`"
      @click="emit('open-preview', { path: part.path, name: part.name })"
    >
      <FileTypeIcon :name="part.name" :size="32" />
      <span class="file-meta">
        <span>{{ getFileExtensionLabel(part.name) || '附件' }} 文件</span>
        <span class="file-size">{{ formatFileSize(part.size) }}</span>
      </span>
    </button>
    <template v-else>
      <button
        v-if="localPlayer && !sourceUrl && !error"
        ref="playButton" type="button" class="media-play"
        :aria-label="`播放${part.type === 'audio' ? '音频' : '视频'} ${part.name}`"
        :aria-disabled="loading" @click="playLocalMedia"
      >
        <Play :size="18" aria-hidden="true" />
        <span role="status">{{ loading ? '正在加载…' : part.type === 'audio' ? '播放音频' : '播放视频' }}</span>
      </button>
      <p v-else-if="loading" class="media-status" role="status">正在加载…</p>
      <p v-else-if="error" class="media-status" role="alert">
        {{ error }}
        <button type="button" @click="localPlayer ? playLocalMedia() : loadMedia()">重试</button>
      </p>
      <button
        v-else-if="part.type === 'image' && sourceUrl"
        type="button"
        class="media-image"
        :aria-label="`预览图片 ${part.name}`"
        @click="imageOpen = true"
      >
        <img :src="sourceUrl" :alt="part.name" referrerpolicy="no-referrer" @error="handlePlaybackError" />
      </button>
      <audio
        ref="player"
        v-else-if="part.type === 'audio' && sourceUrl"
        :src="sourceUrl"
        controls
        controlslist="nodownload"
        preload="metadata"
        :aria-label="part.name"
        @error="handlePlaybackError"
      />
      <video
        ref="player"
        v-else-if="part.type === 'video' && sourceUrl"
        :src="sourceUrl"
        controls
        controlslist="nodownload"
        preload="metadata"
        playsinline
        :aria-label="part.name"
        @error="handlePlaybackError"
      />
    </template>
    <Dropdown v-model:open="menuOpen" :trigger="['click']" placement="bottomLeft" overlay-class-name="assistant-media-menu">
      <button ref="actionButton" type="button" class="media-actions" @keydown.esc="closeActionMenu" :title="downloading ? '正在下载…' : '更多操作'" :aria-label="`${downloading ? '正在下载，更多操作' : '更多操作'} ${part.name}`" aria-haspopup="menu" :aria-expanded="menuOpen">
        <LoaderCircle v-if="downloading" :size="20" class="media-action-loading" aria-hidden="true" />
        <Ellipsis v-else :size="20" aria-hidden="true" />
      </button>
      <template #overlay>
        <Menu @click="handleAction" @keydown.esc="closeActionMenu">
          <MenuItem v-if="remoteMedia" key="open">
            <a :href="part.url" target="_blank" rel="noopener noreferrer">打开原链接</a>
          </MenuItem>
          <template v-else>
            <MenuItem key="download" :disabled="downloading">{{ downloading ? '下载中…' : '下载' }}</MenuItem>
            <MenuItem key="save">保存</MenuItem>
          </template>
        </Menu>
      </template>
    </Dropdown>
    <ChatImageViewer :src="imageOpen ? sourceUrl : ''" :alt="part.name" @close="imageOpen = false" />
    <Modal
      :open="saveOpen"
      title="保存到个人空间"
      ok-text="保存"
      cancel-text="取消"
      :confirm-loading="saving"
      :ok-button-props="{ disabled: !destination || pickerLoading }"
      @ok="saveFile"
      @cancel="!saving && (saveOpen = false)"
    >
      <WorkspacePathPicker v-model="destination" selection-mode="directory" :active="saveOpen" :disabled="saving" @loading-change="pickerLoading = $event" />
    </Modal>
  </section>
</template>

<script setup>
import { computed, nextTick, onActivated, onDeactivated, ref, watch } from 'vue'
import { Ellipsis, LoaderCircle, Play } from '@lucide/vue'
import { Dropdown, Menu, MenuItem, Modal, message } from 'ant-design-vue'
import { threadApi } from '@/apis/agent_api'
import { isRemoteMediaPart } from '../model/assistantMessages.js'
import ChatImageViewer from '@/shared/ui/ChatImageViewer.vue'
import FileTypeIcon from '@/shared/ui/FileTypeIcon.vue'
import WorkspacePathPicker from '@/modules/workspace/ui/WorkspacePathPicker.vue'
import { formatFileSize, getFileExtensionLabel, parseDownloadFilename } from '@/shared/lib/file_utils'

const props = defineProps({
  part: { type: Object, required: true },
  threadId: { type: String, required: true }
})
const emit = defineEmits(['open-preview'])
const remoteMedia = computed(() => isRemoteMediaPart(props.part))
const invalidRemote = computed(() => 'url' in props.part && !remoteMedia.value)
const localPlayer = computed(() => !remoteMedia.value && ['audio', 'video'].includes(props.part.type))
const player = ref(null)
const playButton = ref(null)
const sourceUrl = ref('')
const loading = ref(false)
const error = ref('')
const imageOpen = ref(false)
const menuOpen = ref(false)
const actionButton = ref(null)
const downloading = ref(false)
const saveOpen = ref(false)
const saving = ref(false)
const destination = ref('/saved_artifacts')
const pickerLoading = ref(false)
const active = ref(true)
let mediaRequest

/** 从弹出的操作菜单返回对应附件按钮。 */
function closeActionMenu(event) {
  if (!menuOpen.value) return
  event.stopPropagation()
  event.preventDefault()
  menuOpen.value = false
  actionButton.value?.focus()
}

/** 操作菜单统一服务所有附件，保存前由用户选择个人空间目录。 */
function handleAction({ key }) {
  menuOpen.value = false
  if (key === 'download') downloadFile()
  else if (key === 'save') {
    destination.value = '/saved_artifacts'
    saveOpen.value = true
  }
}

/** 下载复用已读取的媒体字节，普通文件经原有鉴权接口获取。 */
async function downloadFile() {
  downloading.value = true
  let temporaryUrl
  try {
    let url = sourceUrl.value
    let filename = props.part.name
    if (!url) {
      const response = await threadApi.downloadThreadArtifact(props.threadId, props.part.path)
      filename = parseDownloadFilename(response.headers.get('Content-Disposition')) || filename
      url = temporaryUrl = URL.createObjectURL(await response.blob())
    }
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
  } catch (error) {
    message.error(error?.message || '下载失败，请重试。')
  } finally {
    if (temporaryUrl) URL.revokeObjectURL(temporaryUrl)
    downloading.value = false
  }
}

/** 将当前附件保存到用户选择的个人空间目录，失败时保留选择供重试。 */
async function saveFile() {
  saving.value = true
  try {
    const result = await threadApi.saveThreadArtifactToWorkspace(props.threadId, props.part.path, destination.value)
    saveOpen.value = false
    message.success(`已保存到个人空间：${result.saved_path}`)
  } catch (error) {
    message.error(error?.message || '保存失败，请重试。')
  } finally {
    saving.value = false
  }
}

/** 用户请求播放后读取授权文件，保留键盘焦点和浏览器原生控件。 */
async function playLocalMedia() {
  if (loading.value) return
  const request = mediaRequest
  const focused = playButton.value && document.activeElement === playButton.value
  await loadMedia()
  await nextTick()
  if (request.signal.aborted || !player.value) return
  if (focused && document.activeElement === document.body) player.value.focus()
  try {
    await player.value.play()
  } catch {
    // 浏览器拒绝自动开始时，用户仍可从原生控件播放；解码错误由 error 事件显示。
  }
}

/** 公网媒体直接交给浏览器；本地媒体通过鉴权接口读取，不在地址中携带 token。 */
async function loadMedia() {
  const request = mediaRequest
  loading.value = true
  error.value = ''
  try {
    if (remoteMedia.value) {
      sourceUrl.value = props.part.url
      return
    }
    const response = await threadApi.downloadThreadArtifact(props.threadId, props.part.path, request.signal)
    const blob = await response.blob()
    if (request.signal.aborted) return
    if (sourceUrl.value.startsWith('blob:')) URL.revokeObjectURL(sourceUrl.value)
    sourceUrl.value = URL.createObjectURL(blob)
  } catch {
    if (!request.signal.aborted) error.value = '无法加载媒体，文件可能已移动或访问权限已变更。'
  } finally {
    if (!request.signal.aborted) loading.value = false
  }
}

/** 解码失败时保留下载入口，不把不可播放的媒体伪装为成功预览。 */
function handlePlaybackError() {
  error.value = remoteMedia.value ? '无法加载此媒体，请重试或打开原链接。' : '当前浏览器无法预览此媒体，可下载文件查看。'
}

onActivated(() => { active.value = true })
onDeactivated(() => { active.value = false })

watch([active, () => props.threadId, () => props.part.path, () => props.part.type, () => props.part.url, invalidRemote], (_, __, onCleanup) => {
  mediaRequest = new AbortController()
  sourceUrl.value = ''
  error.value = ''
  loading.value = false
  imageOpen.value = false
  menuOpen.value = false
  saveOpen.value = false
  onCleanup(() => {
    mediaRequest.abort()
    // 保活切页时也要停止解码和网络读取，迟到的点播交给已取消的 signal 丢弃。
    if (player.value) {
      player.value.pause()
      player.value.removeAttribute('src')
      player.value.load()
    }
    if (sourceUrl.value.startsWith('blob:')) URL.revokeObjectURL(sourceUrl.value)
  })
  if (active.value && !invalidRemote.value && (props.part.type === 'image' || remoteMedia.value)) loadMedia()
}, { immediate: true })
</script>

<style scoped lang="less">
.assistant-message-media {
  position: relative;
  margin: 12px 0;
  width: 480px;
  max-width: 100%;
  min-width: 0;

  &:first-child { margin-top: 0; }
  &:last-child { margin-bottom: 0; }

  audio, video {
    display: block;
    width: 100%;
    max-height: 360px;
    border-radius: 10px;
  }

  &[data-media-type='image'] {
    width: fit-content;
    max-width: min(480px, 100%);
  }

  &[data-media-type='audio'], &[data-media-type='file'] {
    width: 360px;
  }

  &[data-media-type='file'] { width: 240px; }

  &:hover, &:focus-within, &.menu-open, &.is-downloading {
    .media-actions { opacity: 1; pointer-events: auto; }
  }
}

.assistant-file-card {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  padding: 4px 0;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--color-text);
  text-align: left;
  font: inherit;
  cursor: pointer;
}

.file-meta { display: flex; flex-direction: column; gap: 2px; }
.file-size { color: var(--color-text-secondary); font-size: 12px; }
:global(.assistant-media-menu .ant-dropdown-menu) { min-width: 120px; }
.media-action-loading { animation: media-action-spin 1s linear infinite; }
@keyframes media-action-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) {
  .media-action-loading { animation: none; }
}

.media-actions {
  position: absolute;
  right: -52px;
  bottom: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  padding: 0;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--color-text-secondary);
  opacity: 0;
  pointer-events: none;
  cursor: pointer;

  // 桥接卡片与外侧按钮的间距，鼠标移向菜单时保持悬浮状态。
  &::before { content: ''; position: absolute; right: 100%; width: 20px; height: 100%; }
  &:hover { background: var(--gray-100); color: var(--color-text); }
}

@media (hover: none) {
  .media-actions { opacity: 1; pointer-events: auto; }
}

.media-play {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: 44px;
  padding: 8px 16px;
  border: 1px solid var(--border-surface);
  border-radius: 8px;
  background: var(--gray-25);
  color: var(--color-text);
  font: inherit;
  cursor: pointer;
}

.media-image {
  display: block;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: zoom-in;
  max-width: 100%;

  img {
    display: block;
    max-width: 100%;
    max-height: 360px;
    border-radius: 8px;
    object-fit: contain;
  }
}

:global(.dark) .assistant-message-media {
  color-scheme: dark;
}

.media-status {
  margin: 0;
  padding: 12px;
  border-radius: 8px;
  background: var(--gray-50);
  color: var(--color-text-secondary);
  font-size: 13px;
}

.media-status button {
  color: var(--main-color);
  background: var(--gray-25);
  border: 1px solid var(--gray-150);
  border-radius: 6px;
  padding: 6px 10px;
  cursor: pointer;
}

button:focus-visible, a:focus-visible {
  outline: 2px solid var(--main-color);
  outline-offset: 2px;
}
</style>
