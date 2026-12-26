<script setup>
import { ref } from 'vue'
import { RefreshCw, Upload } from '@lucide/vue'
import FallbackAvatar from '@/shared/ui/FallbackAvatar.vue'

const name = defineModel('name', { type: String, required: true })
defineProps({
  icon: { type: String, default: '' },
  seed: { type: String, required: true },
  previewName: { type: String, required: true },
  creating: Boolean,
  uploading: Boolean,
  uploadDisabled: Boolean,
  beforeUpload: { type: Function, required: true }
})
const nameInput = ref(null)
defineExpose({ nameInput })
</script>

<template>
  <div class="agent-profile-header" :class="{ 'create-mode': creating }">
    <div class="agent-icon-preview">
      <div class="agent-profile-main">
        <div class="agent-avatar-column">
          <a-upload
            :show-upload-list="false"
            :before-upload="beforeUpload"
            :disabled="uploadDisabled"
            :aria-label="icon ? '更换头像' : '上传头像'"
            accept="image/*"
          >
            <div class="agent-icon-upload" :class="{ uploading }">
              <FallbackAvatar
                :src="icon"
                :name="previewName"
                :seed="seed"
                kind="agent"
                :size="56"
                shape="rounded"
                :alt="`${previewName}头像`"
                class="agent-icon-preview-avatar"
              />
              <div class="agent-icon-mask" aria-hidden="true">
                <RefreshCw v-if="uploading" :size="16" class="spinning" />
                <Upload v-else :size="16" />
                <span>{{ icon ? '更换头像' : '上传头像' }}</span>
              </div>
            </div>
          </a-upload>
        </div>
        <div class="agent-icon-preview-text">
          <input
            ref="nameInput"
            v-model="name"
            class="agent-inline-name-input"
            type="text"
            :aria-required="creating"
            placeholder="点击输入智能体名称"
            aria-label="智能体名称"
          />
          <slot />
        </div>
      </div>
    </div>
  </div>
</template>

<style lang="less" scoped>
.agent-icon-preview {
  display: flex;
  align-items: center;
  justify-content: space-between;
  width: 100%;
  min-width: 0;
  gap: 16px;

  :deep(.ant-upload) {
    display: block;
  }
}

.agent-profile-main {
  display: inline-flex;
  align-items: center;
  min-width: 0;
  gap: 10px;
}

.agent-icon-upload {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 56px;
  height: 56px;
  overflow: hidden;
  border: 1px solid var(--gray-200);
  border-radius: 12px;
  background: var(--main-30);
  cursor: pointer;
  transition:
    border-color 0.16s ease,
    box-shadow 0.16s ease;

  .agent-icon-preview-avatar {
    width: 100%;
    height: 100%;
    border: 0;
  }

  &:hover,
  &:focus-within,
  &.uploading {
    border-color: var(--main-300);
    box-shadow: 0 0 0 3px var(--main-50);
  }

  &:hover .agent-icon-mask,
  &:focus-within .agent-icon-mask,
  &.uploading .agent-icon-mask {
    opacity: 1;
  }
}

.agent-icon-mask {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  background: color-mix(in srgb, var(--gray-900) 62%, transparent);
  color: var(--gray-0);
  font-size: 11px;
  font-weight: 600;
  opacity: 0;
  transition: opacity 0.16s ease;
}

.agent-icon-preview-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  gap: 4px;
  line-height: 1.25;
}

.agent-inline-name-input {
  width: 200px;
  max-width: 100%;
  padding: 1px 4px;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--gray-900);
  caret-color: var(--main-700);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.35;
  transition:
    border-color 0.16s ease,
    background 0.16s ease,
    box-shadow 0.16s ease;

  &::placeholder {
    color: var(--gray-400);
  }

  &:hover {
    border-color: var(--gray-300);
    background: var(--gray-0);
  }

  &:focus {
    border-color: var(--main-300);
    background: var(--gray-0);
    box-shadow: 0 0 0 3px var(--main-50);
    outline: none;
  }
}

.agent-profile-header.create-mode {
  .agent-icon-preview { align-items: flex-start; }
  .agent-profile-main { align-items: center; flex: 1; gap: 16px; }
  .agent-icon-preview-text { flex: 1; gap: 8px; }
  .agent-icon-upload { border: 0; background: transparent; }
  .agent-inline-name-input { width: 100%; min-height: 40px; padding: 8px 12px; border-color: var(--gray-200); border-radius: 6px; background: transparent; font-family: inherit; font-size: 14px; font-weight: 400; }
  .agent-inline-name-input {
    &:hover { border-color: var(--gray-200); }
    &:focus { border-color: var(--main-color); box-shadow: 0 0 0 3px var(--main-50); }
  }
}

.spinning {
  animation: spin 1s linear infinite;
}

@keyframes spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}

@media (max-width: 768px) {
  .agent-icon-preview {
    flex-direction: column;
    align-items: stretch;
  }

  .agent-profile-main {
    width: 100%;
  }
}

@media (max-width: 600px) {
  .create-mode .agent-icon-preview-text { display: contents; }
  .create-mode .agent-profile-main { display: grid; grid-template-columns: 80px minmax(0, 1fr); gap: 8px 16px; }
  .create-mode .agent-avatar-column { grid-row: 1 / 3; align-self: start; }
}
</style>
