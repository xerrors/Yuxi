<template>
  <div
    class="info-card"
    :class="{
      'info-card-disabled': disabled,
      'info-card-clickable': clickable,
      'info-card-mini': variant === 'mini'
    }"
    @click="clickable && !disabled && $emit('click')"
  >
    <template v-if="variant === 'mini'">
      <div class="info-card-mini-row">
        <div
          class="info-card-icon"
          :class="{
            'info-card-icon-colored': iconColor,
            'info-card-icon-bordered': iconBorder
          }"
          :style="iconColor ? { '--info-card-icon-color': iconColor } : undefined"
        >
          <slot name="icon">
            <component :is="defaultIcon" v-if="defaultIcon" :size="16" />
          </slot>
        </div>
        <div class="info-card-info">
          <button v-if="clickable" type="button" class="info-card-name" :title="title" :disabled="disabled">{{ title }}</button>
          <span v-else class="info-card-name" :title="title">{{ title }}</span>
          <span v-if="description" class="info-card-mini-desc" :title="description">
            {{ description }}
          </span>
        </div>
        <div v-if="$slots.action || actionLabel" class="info-card-mini-action">
          <slot name="action">
            <button
              type="button"
              class="card-action-btn"
              :class="`card-action-btn--${actionVariant || 'primary'}`"
              @click.stop="$emit('actionClick')"
            >
              {{ actionLabel }}
            </button>
          </slot>
        </div>
        <div v-if="$slots['card-more-action-corner']" class="card-more-action-corner" @click.stop>
          <a-dropdown :trigger="['click']" placement="bottomRight" :open="menuOpen" @openChange="menuOpen = $event">
            <button ref="menuTrigger" type="button" class="card-more-action-trigger" aria-label="更多操作" aria-haspopup="menu" :aria-expanded="menuOpen" @keydown="openMenuFromKeyboard">
              <MoreHorizontal :size="18" />
            </button>
            <template #overlay>
              <div ref="menuContent" @keydown.capture="navigateMenu" @click.capture="closeMenu">
                <slot name="card-more-action-corner" />
              </div>
            </template>
          </a-dropdown>
        </div>
      </div>
    </template>

    <template v-else>
      <div class="info-card-header">
        <div
          class="info-card-icon"
          :class="{
            'info-card-icon-colored': iconColor,
            'info-card-icon-bordered': iconBorder
          }"
          :style="iconColor ? { '--info-card-icon-color': iconColor } : undefined"
        >
          <slot name="icon">
            <component :is="defaultIcon" v-if="defaultIcon" :size="16" />
          </slot>
        </div>
        <div class="info-card-info">
          <button v-if="clickable" type="button" class="info-card-name" :title="title" :disabled="disabled">{{ title }}</button>
          <span v-else class="info-card-name" :title="title">{{ title }}</span>
          <span v-if="subtitle" class="info-card-subtitle" :title="subtitle">{{ subtitle }}</span>
        </div>
        <div
          v-if="$slots.status || actionLabel || status || $slots.actions"
          class="info-card-status"
        >
          <slot name="status" />
          <slot name="actions" />
          <template v-if="!$slots.status && !$slots.actions">
            <button
              v-if="actionLabel"
              type="button"
              class="card-action-btn"
              :class="`card-action-btn--${actionVariant || 'primary'}`"
              @click.stop="$emit('actionClick')"
            >
              {{ actionLabel }}
            </button>
            <template v-else-if="status">
              <span
                v-if="status.label"
                class="card-status-tag"
                :class="`card-status-tag--${status.level || 'info'}`"
                >{{ status.label }}</span
              >
              <span
                v-if="status.showDot !== false"
                class="card-status-dot"
                :class="`card-status-dot--${statusDotColor}`"
              ></span>
            </template>
          </template>
        </div>
        <div v-if="$slots['card-more-action-corner']" class="card-more-action-corner" @click.stop>
          <a-dropdown :trigger="['click']" placement="bottomRight" :open="menuOpen" @openChange="menuOpen = $event">
            <button ref="menuTrigger" type="button" class="card-more-action-trigger" aria-label="更多操作" aria-haspopup="menu" :aria-expanded="menuOpen" @keydown="openMenuFromKeyboard">
              <MoreHorizontal :size="18" />
            </button>
            <template #overlay>
              <div ref="menuContent" @keydown.capture="navigateMenu" @click.capture="closeMenu">
                <slot name="card-more-action-corner" />
              </div>
            </template>
          </a-dropdown>
        </div>
      </div>

      <div v-if="$slots.info" class="info-card-body">
        <slot name="info" />
      </div>
      <div v-else-if="description" class="info-card-desc" :title="description">
        {{ description }}
      </div>
      <div v-else-if="info && info.length > 0" class="info-card-info-rows">
        <div v-for="(row, idx) in info" :key="idx" class="info-row">
          <span class="info-label">{{ row.label }}</span>
          <span class="info-value">{{ row.value }}</span>
        </div>
      </div>

      <div
        v-if="$slots.tags || $slots['tag-actions'] || (normalizedTags && normalizedTags.length > 0)"
        class="info-card-tags"
      >
        <slot name="tags">
          <span
            v-for="(tag, idx) in normalizedTags"
            :key="idx"
            class="card-tag"
            :class="tag.color ? `tag-${tag.color}` : ''"
            :style="tag.bgColor ? { backgroundColor: tag.bgColor } : {}"
            >{{ tag.name }}</span
          >
        </slot>
        <div v-if="$slots['tag-actions']" class="info-card-tag-actions">
          <slot name="tag-actions" />
        </div>
      </div>

      <div v-if="$slots.footer" class="info-card-footer">
        <slot name="footer" />
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, ref, watchPostEffect } from 'vue'
import { MoreHorizontal, Plug } from '@lucide/vue'

const props = defineProps({
  title: { type: String, required: true },
  subtitle: { type: String, default: '' },
  description: { type: String, default: '' },
  info: { type: Array, default: () => [] },
  disabled: { type: Boolean, default: false },
  clickable: { type: Boolean, default: true },
  defaultIcon: { type: [Object, String, Function], default: () => Plug },
  iconColor: { type: String, default: '' },
  iconBorder: { type: Boolean, default: false },
  tags: { type: Array, default: () => [] },
  status: { type: Object, default: null },
  actionLabel: { type: String, default: '' },
  actionVariant: { type: String, default: 'primary' },
  variant: { type: String, default: 'default' }
})

const menuOpen = ref(false)
const menuTrigger = ref(null)
const menuContent = ref(null)
const keyboardEntry = ref('')

/** 菜单项由 Ant 渲染，卡片负责将键盘焦点交给可用操作。 */
const menuItems = () => Array.from(menuContent.value?.querySelectorAll('[role="menuitem"]:not([aria-disabled="true"])') || [])
/** 从触发按钮进入菜单，向上键定位最后一个可用操作。 */
const openMenuFromKeyboard = (event) => {
  if (!['Enter', ' ', 'ArrowDown', 'ArrowUp'].includes(event.key)) return
  event.preventDefault()
  keyboardEntry.value = event.key === 'ArrowUp' ? 'last' : 'first'
  menuOpen.value = true
}
watchPostEffect((onCleanup) => {
  if (!menuOpen.value || !keyboardEntry.value || !menuContent.value) return
  const entry = keyboardEntry.value
  let frame
  // Dropdown 在独立渲染周期显示浮层，隐藏时调用 focus 不生效。
  const focusVisibleItem = () => {
    const items = menuItems()
    const item = entry === 'last' ? items.at(-1) : items[0]
    if (item?.getClientRects().length) {
      item.focus()
      keyboardEntry.value = ''
    } else {
      frame = requestAnimationFrame(focusVisibleItem)
    }
  }
  frame = requestAnimationFrame(focusVisibleItem)
  onCleanup(() => cancelAnimationFrame(frame))
})

/** 先归还焦点再执行菜单操作，后续弹窗可以正常接管焦点。 */
const closeMenu = () => {
  menuOpen.value = false
  keyboardEntry.value = ''
  menuTrigger.value?.focus()
}
/** 在平级菜单项间移动，退出菜单时恢复自然的 Tab 顺序。 */
const navigateMenu = (event) => {
  const items = menuItems()
  const index = items.indexOf(document.activeElement)
  if (event.key === 'Escape' || event.key === 'Tab') {
    if (event.key === 'Escape') event.preventDefault()
    event.stopPropagation()
    closeMenu()
  } else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
    event.preventDefault()
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1
      : (index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length
    items[next]?.focus()
  } else if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    event.stopPropagation()
    items[index]?.click()
  }
}

const statusDotColor = computed(() => {
  if (!props.status) return 'off'
  const level = props.status.level
  if (level === 'success') return 'on'
  if (level === 'warning' || level === 'error') return level
  return 'off'
})

defineEmits(['click', 'actionClick'])

const normalizedTags = computed(() => {
  if (!props.tags || props.tags.length === 0) return []
  return props.tags.map((t) => {
    if (typeof t === 'string') return { name: t }
    return { name: t.name || t.label || '', color: t.color, bgColor: t.bgColor }
  })
})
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
  &-clickable { cursor: pointer; }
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

    &-bordered {
      border: 1px solid
        color-mix(in srgb, var(--info-card-icon-color, var(--gray-600)) 24%, var(--gray-150));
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

  &-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin: 0 -16px -16px;
    padding: 10px 16px;
    border-top: 1px solid var(--gray-100);
    background: var(--gray-10);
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

.card-more-action-corner {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;

  .card-more-action-trigger {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    min-width: 28px;
    height: 28px;
    padding: 0;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--gray-500);
    box-shadow: none;
    cursor: pointer;
  }

  .card-more-action-trigger:hover,
  .card-more-action-trigger:focus-visible {
    border: 0;
    background: var(--gray-100);
    color: var(--gray-800);
  }
}

.card-action-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 6px;
  min-width: 52px;
  min-height: 24px;
  padding: 0 9px;
  border: 1px solid transparent;
  box-shadow: none;
  font-size: 11px;
  font-weight: 600;
  line-height: 1;
  transition:
    background-color 0.18s ease,
    border-color 0.18s ease,
    color 0.18s ease;
  cursor: pointer;
  appearance: none;
  background: var(--gray-100);
  color: var(--gray-700);

  &:hover,
  &:focus {
    outline: none;
    border-color: var(--gray-300);
    background: var(--gray-150);
    color: var(--gray-900);
  }

  &--danger {
    background: var(--color-error-50);
    color: var(--color-error-700);

    &:hover,
    &:focus {
      border-color: var(--color-error-100);
      background: var(--color-error-50);
      color: var(--color-error-900);
    }
  }
}

.card-status-tag {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 24px;
  padding: 0 9px;
  border-radius: 4px;
  background: var(--gray-100);
  color: var(--gray-600);
  font-size: 11px;
  font-weight: 500;

  &--success,
  &--on {
    background: var(--color-success-50);
    color: var(--color-success-700);
  }

  &--warning {
    background: var(--color-warning-50);
    color: var(--color-warning-700);
  }

  &--error {
    background: var(--color-error-50);
    color: var(--color-error-700);
  }

  &--info {
    background: var(--gray-100);
    color: var(--gray-600);
  }
}

.card-status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--color-success-500);
  flex-shrink: 0;

  &--off {
    background: var(--gray-300);
  }

  &--warning {
    background: var(--color-warning-500);
  }

  &--error {
    background: var(--color-error-500);
  }

  &--on {
    background: var(--color-success-500);
  }
}
</style>
