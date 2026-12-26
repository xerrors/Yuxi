<template>
  <template v-for="(part, index) in parts" :key="index">
    <a
      v-if="part.link" class="github-ref" :href="part.link.url" target="_blank" rel="noopener noreferrer"
      :title="part.link.name"
    >{{ part.text }}</a>
    <template v-else>{{ part.text }}</template>
  </template>
</template>

<script setup>
defineProps({ parts: { type: Array, required: true } })
</script>

<style scoped>
.github-ref { color: var(--main-700); text-decoration: none; }
.github-ref:hover, .github-ref:focus-visible { text-decoration: underline; }
</style>
