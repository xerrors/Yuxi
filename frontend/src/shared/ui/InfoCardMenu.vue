<template>
  <div class="card-more-action-corner" @click.stop>
    <a-dropdown
      :trigger="['click']"
      placement="bottomRight"
      :open="menuOpen"
      @openChange="menuOpen = $event"
    >
      <button
        ref="menuTrigger"
        type="button"
        class="card-more-action-trigger"
        aria-label="更多操作"
        aria-haspopup="menu"
        :aria-expanded="menuOpen"
        @keydown="openMenuFromKeyboard"
      >
        <MoreHorizontal :size="18" />
      </button>
      <template #overlay>
        <div ref="menuContent" @keydown.capture="navigateMenu" @click.capture="closeMenu">
          <slot />
        </div>
      </template>
    </a-dropdown>
  </div>
</template>

<script setup>
import { ref, watchPostEffect } from 'vue'
import { MoreHorizontal } from '@lucide/vue'

const menuOpen = ref(false)
const menuTrigger = ref(null)
const menuContent = ref(null)
const keyboardEntry = ref('')

/** 菜单项由 Ant 渲染，卡片负责将键盘焦点交给可用操作。 */
const menuItems = () =>
  Array.from(
    menuContent.value?.querySelectorAll('[role="menuitem"]:not([aria-disabled="true"])') || []
  )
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
    const next =
      event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? items.length - 1
          : (index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length
    items[next]?.focus()
  } else if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    event.stopPropagation()
    items[index]?.click()
  }
}
</script>

<style lang="less" scoped>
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
</style>
