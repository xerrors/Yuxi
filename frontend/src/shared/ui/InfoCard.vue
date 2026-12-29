<template>
  <div
    class="info-card"
    :class="{
      'info-card-disabled': disabled,
      'info-card-clickable': clickable,
      'info-card-mini': mini
    }"
    @click="clickable && !disabled && $emit('click')"
  >
    <div :class="mini ? 'info-card-mini-row' : 'info-card-header'">
      <div
        class="info-card-icon"
        :class="{ 'info-card-icon-colored': iconColor }"
        :style="iconColor ? { '--info-card-icon-color': iconColor } : undefined"
      >
        <slot name="icon">
          <component :is="defaultIcon" v-if="defaultIcon" :size="16" />
        </slot>
      </div>
      <div class="info-card-info">
        <button
          v-if="clickable"
          type="button"
          class="info-card-name"
          :title="title"
          :aria-label="openLabel"
          :disabled="disabled"
        >
          {{ title }}
        </button>
        <span v-else class="info-card-name" :title="title">{{ title }}</span>
        <span
          v-if="subtitle"
          :class="mini ? 'info-card-mini-desc' : 'info-card-subtitle'"
          :title="subtitle"
        >
          {{ subtitle }}
        </span>
      </div>
      <div v-if="$slots.actions" :class="mini ? 'info-card-mini-action' : 'info-card-status'">
        <slot name="actions" />
      </div>
      <InfoCardMenu v-if="$slots['card-more-action-corner']">
        <slot name="card-more-action-corner" />
      </InfoCardMenu>
    </div>

    <template v-if="!mini">
      <div v-if="description" class="info-card-desc" :title="description">
        {{ description }}
      </div>
      <div v-else-if="info.length" class="info-card-info-rows">
        <div v-for="(row, idx) in info" :key="idx" class="info-row">
          <span class="info-label">{{ row.label }}</span>
          <span class="info-value">{{ row.value }}</span>
        </div>
      </div>

      <div v-if="$slots.tags || $slots['tag-actions'] || tags.length" class="info-card-tags">
        <slot name="tags">
          <span
            v-for="(tag, idx) in tags"
            :key="idx"
            class="card-tag"
            :class="tag.color ? `tag-${tag.color}` : ''"
            >{{ tag.name }}</span
          >
        </slot>
        <div v-if="$slots['tag-actions']" class="info-card-tag-actions">
          <slot name="tag-actions" />
        </div>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { Plug } from '@lucide/vue'
import InfoCardMenu from './InfoCardMenu.vue'

const props = defineProps({
  title: { type: String, required: true },
  subtitle: { type: String, default: '' },
  description: { type: String, default: '' },
  info: { type: Array, default: () => [] },
  disabled: { type: Boolean, default: false },
  clickable: { type: Boolean, default: true },
  defaultIcon: { type: [Object, String, Function], default: () => Plug },
  iconColor: { type: String, default: '' },
  openLabel: String,
  tags: { type: Array, default: () => [] },
  variant: { type: String, default: 'default' }
})

defineEmits(['click'])

const mini = computed(() => props.variant === 'mini')
</script>

<style lang="less" scoped>
.info-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px;
  border-radius: 8px;
  border: 1px solid var(--border-surface);
  background: var(--gray-0);
  cursor: default;
  &-clickable {
    cursor: pointer;
  }
  transition:
    border-color 0.2s ease,
    background-color 0.2s ease;
  overflow: hidden;

  &:hover {
    border-color: var(--border-surface-hover);
    background: var(--gray-25);
  }

  &-disabled {
    opacity: 0.65;
    cursor: default;
  }

  &-header {
    display: flex;
    align-items: center;
    gap: 10px;
  }

  &-icon {
    width: 32px;
    height: 32px;
    border-radius: 7px;
    background: var(--gray-50);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    color: var(--gray-600);
    font-size: 16px;
    overflow: hidden;

    img {
      width: 20px;
      height: 20px;
      object-fit: contain;
    }

    &-colored {
      color: var(--info-card-icon-color);
      background: color-mix(in srgb, var(--info-card-icon-color) 7%, var(--gray-0));
    }
  }

  &-info {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
  }

  &-name {
    padding: 0;
    border: 0;
    background: transparent;
    font-family: inherit;
    text-align: left;
    cursor: inherit;

    &:focus-visible {
      outline: 2px solid var(--main-color);
      outline-offset: -2px;
      border-radius: 3px;
    }
    font-size: 14px;
    font-weight: 500;
    color: var(--gray-900);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  &-subtitle {
    font-size: 12px;
    color: var(--gray-600);
    font-family: monospace;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  &-status {
    flex-shrink: 0;
    display: flex;
    align-items: center;
    gap: 4px;
    min-height: 24px;
  }

  &-desc {
    font-size: 13px;
    color: var(--color-text-secondary);
    line-height: 20px;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
    min-height: 40px;
  }

  &-info-rows {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .info-row {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 13px;
  }

  .info-label {
    color: var(--gray-500);
    min-width: 72px;
    flex-shrink: 0;
  }

  .info-value {
    color: var(--gray-700);
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  &-tags {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }

  &-tag-actions {
    display: flex;
    align-items: center;
    margin-left: auto;
  }

  &-mini {
    padding: 16px 14px;
    gap: 0;
  }

  &-mini-row {
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
  }

  &-mini-desc {
    margin-top: 2px;
    color: var(--gray-500);
    font-size: 13px;
    line-height: 18px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  &-mini-action {
    display: flex;
    align-items: center;
    flex-shrink: 0;
  }
}

.card-tag.tag-gray {
  border: 0;
  background: var(--gray-100);
  color: var(--gray-600);
}
</style>
