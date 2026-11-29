<template>
  <div class="sidebar-page-layout">
    <slot name="sidebar" />
    <section class="sidebar-page-content">
      <slot />
    </section>
  </div>
</template>

<style scoped lang="less">
.sidebar-page-layout {
  --sidebar-page-heading-height: 44px;
  --sidebar-page-nav-width: clamp(188px, 15vw, 240px);
  display: grid;
  grid-template-columns: var(--sidebar-page-nav-width) minmax(0, 1fr);
  flex: 1;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  background: var(--gray-0);
}

.sidebar-page-content {
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}

@media (max-width: 1023px) {
  .sidebar-page-layout {
    --sidebar-page-nav-width: 164px;
  }
}
</style>
