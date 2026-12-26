<template>
  <header class="chat-header">
    <div class="header__left"><slot name="left" /></div>
    <div class="header__right"><slot name="right" /></div>
  </header>
</template>

<style lang="less" scoped>
.chat-header {
  display: flex;
  flex: none;
  align-items: center;
  min-width: 0;
  min-height: var(--session-header-height, 40px);
  padding-inline: var(--session-header-padding-inline, 8px);
  gap: 8px;
  box-sizing: border-box;
  user-select: none;
  z-index: 10;
}

.header__left,
.header__right {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 8px;
}

.header__left { margin-inline-end: auto; }
.header__right { justify-content: flex-end; }
.header__right:empty { display: none; }

.workspace-header {
  border-block-end: 1px solid var(--border-surface);
  background: var(--bg-page);
  container-type: inline-size;
}
</style>
