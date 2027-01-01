// 持久 fixture 的同段四来源为三个网页和一份知识文件，第二段使用同一知识文件。
// 已登录并打开真实会话后运行：playwright-cli run-code --filename=frontend/test/browser/sourceCapsules.js
// prettier-ignore
async (page) => {
  const check = (value, message) => { if (!value) throw new Error(message) }
  const card = page.getByRole('dialog', { name: '来源预览', exact: true })
  const capsules = page.locator('.reference-citation')
  const viewport = page.viewportSize()
  await capsules.first().hover()
  await card.waitFor()
  await card.hover()
  await page.waitForTimeout(250)
  check(await card.isVisible(), '指针移到卡片时必须保持可读')
  await page.mouse.move(0, 0)
  await capsules.first().focus()
  await page.keyboard.press('ArrowDown')
  check(await card.getByRole('button', { name: '下一个来源', exact: true }).evaluate(el => el === document.activeElement), '键盘可进入来源卡片')
  for (let index = 0; index < 3; index++) await page.keyboard.press('Enter')
  await page.waitForTimeout(250)
  check(await card.getByRole('button', { name: '下一个来源', exact: true }).getAttribute('aria-disabled') === 'true', '末页必须显式标记不可再向后')
  check(await card.getByText('第 8–12 行', { exact: true }).isVisible(), '知识来源的权威行号保留')
  await card.getByRole('button', { name: '查看原文', exact: true }).click()
  const reader = page.getByRole('region', { name: '知识文档正文' })
  const highlighted = reader.locator('.reader-line-highlight')
  await highlighted.first().waitFor()
  check((await highlighted.locator('.reader-line-number').allTextContents()).join(',') === '8,9,10,11,12', '高亮范围应与引用行号一致')
  check((await highlighted.allTextContents()).join('').includes('知识库证据'), '切换到知识来源后必须打开正确原文')
  await reader.getByRole('button', { name: '关闭文档' }).click()
  await reader.waitFor({ state: 'detached' })
  await capsules.first().focus()
  await page.keyboard.press('ArrowDown')
  await page.keyboard.press('Escape')
  await card.waitFor({ state: 'detached' })
  check(await capsules.first().evaluate(el => el === document.activeElement), '关闭预览后焦点回到原胶囊')
  // 320×200 专门复现浮层需要同时限制宽度、高度并在内部滚动的场景。
  await page.setViewportSize({ width: 320, height: 200 })
  await capsules.first().focus()
  // 胶囊聚焦会滚动原文；等滚动完成后再验证卡片自己的滚动。
  await page.waitForTimeout(400)
  await page.keyboard.press('ArrowDown')
  await card.waitFor()
  const scrolled = await card.evaluate(el => { el.scrollTop = el.scrollHeight; return el.scrollTop > 0 })
  await page.waitForTimeout(250)
  check(scrolled && await card.isVisible(), '卡片内部滚动不能关闭预览')
  await page.keyboard.press('Escape')
  if (viewport) await page.setViewportSize(viewport)
  return { keyboardPagination: true, sourceOpened: true, internalScroll: true }
}
