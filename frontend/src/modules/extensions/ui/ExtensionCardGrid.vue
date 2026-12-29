<template>
  <div
    class="extension-card-grid"
    :style="{ gridTemplateColumns: `repeat(auto-fill, minmax(min(100%, ${minWidth}px), 1fr))` }"
  >
    <slot />
  </div>
</template>

<script setup>
defineProps({
  minWidth: { type: Number, default: 280 }
})
</script>

<style lang="less" scoped>
.extension-card-grid {
  display: grid;
  gap: 16px;
  padding: 16px var(--page-padding);
}
</style>
