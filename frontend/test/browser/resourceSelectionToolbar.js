// 真实 Vite 页面执行：playwright-cli -s=<session> run-code --filename=frontend/test/browser/resourceSelectionToolbar.js
// prettier-ignore
async page => {
  const check = (value, message) => { if (!value) throw new Error(message) }
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.evaluate(async () => {
    const main = await (await fetch('/src/app/main.js')).text()
    const { createApp, h, ref, resolveComponent } = await import(main.match(/from "([^"]*\/vue\.js[^"']*)"/)[1])
    const { default: Form } = await import('/src/modules/agents/ui/AgentRuntimeConfigForm.vue')
    const { useThemeStore } = await import('/src/shared/model/theme.js')
    const root = document.querySelector('#app').__vue_app__
    const theme = useThemeStore(root.config.globalProperties.$pinia)
    const themeMode = theme.themeMode
    const savedTheme = localStorage.getItem('theme')
    const config = ref({})
    const readonly = ref(false)
    const skills = ['数据汇总', '图像生成', '研究', '交互组件', '页面验证', '浏览器操作'].map((name, index) => ({ key: `skill-${index}`, name }))
    const items = ref({
      tools: { name: '工具', kind: 'tools', type: 'list', supports_all: true, default: 'all', description: '内置的工具。默认选择当前用户可用的全部工具。', options: ['豆包 网页搜索', '向用户提问', '安装技能', '记录改进线索', 'OCR 解析文件', '展示交付物'].map((name, index) => ({ key: `tool-${index}`, name })) },
      knowledges: { name: '知识库', kind: 'knowledges', type: 'list', supports_all: true, default: 'all', description: '知识库列表，默认选择当前用户可访问的全部知识库。', options: [{ key: 'kb-a', name: '示例知识库' }] },
      mcps: { name: '连接器', kind: 'mcps', type: 'list', supports_all: true, default: [], description: '选择智能体直接使用的连接器。', options: [{ key: 'search', name: '知识检索' }] },
      skills: { name: 'Skills', kind: 'skills', type: 'list', supports_all: true, default: 'all', description: '选择共享和内置 Skill。', options: skills },
      preload_skills: { name: '预加载 Skills', kind: 'skills', type: 'list', supports_all: true, default: [], options: skills.slice(0, 2) },
      plugins: { name: '插件', kind: 'plugins', type: 'list', default: [], options: [{ key: 'knowledge-base', name: '知识库插件' }] },
      summary_threshold: { name: '上下文摘要触发阈值', type: 'number', default: 256, description: '超出此阈值时启用摘要。' }
    })
    const host = document.createElement('div')
    host.id = 'resource-selection-check'
    Object.assign(host.style, { position: 'fixed', inset: '32px 32px auto', maxWidth: '1000px', maxHeight: 'calc(100vh - 64px)', overflowY: 'auto', margin: '0 auto', padding: '24px', zIndex: 900, background: 'var(--gray-0)' })
    document.body.append(host)
    const app = createApp({ render: () => h(Form, {
      modelValue: config.value, configurableItems: items.value, readonly: readonly.value,
      'onUpdate:modelValue': value => { config.value = value }
    }, {
      'resource-actions': ({ field }) => {
        const text = { mcps: '新增连接器', skills: '创建共享 Skill' }[field]
        return text ? h(resolveComponent('AButton'), { type: 'text', size: 'small', class: 'inline-action-btn' }, () => text) : null
      }
    }) })
    app.use(root.config.globalProperties.$pinia)
    Object.assign(app._context.components, root._context.components)
    app.mount(host)
    window.__resourceSelection = { app, host, config, items, readonly, theme, themeMode, savedTheme }
  })
  const host = page.locator('#resource-selection-check')
  const fieldFor = name => host.locator('.config-item').filter({ has: page.getByRole('heading', { name, exact: true }) })
  const tools = fieldFor('工具')
  const knowledge = fieldFor('知识库')
  const checkPlacement = async (name, headingActions, toolbarActions) => {
    const field = fieldFor(name)
    const header = field.locator('.config-field-heading')
    const toolbar = field.locator('.selection-toolbar')
    const title = await header.getByRole('heading', { name, exact: true }).boundingBox()
    const hint = await field.locator('.selection-count').boundingBox()
    const center = box => box.y + box.height / 2
    check(hint.y > title.y + title.height, `${name} 选择状态必须在标题下方`)
    check(await header.locator('.resource-heading-actions').getByRole('button').count() === headingActions.length, `${name} 标题只放配置和创建`)
    for (const actionName of headingActions) {
      const action = header.getByRole('button', { name: actionName, exact: true })
      const box = await action.boundingBox()
      check(box.x > title.x + title.width && Math.abs(center(title) - center(box)) < 1, `${name} 的 ${actionName} 必须和标题同排靠右`)
      check(await action.evaluate(el => el.closest('label') === null), '操作按钮不能放在表单 label 中')
    }
    for (const actionName of toolbarActions) {
      const action = toolbar.getByRole('button', { name: actionName, exact: true })
      const box = await action.boundingBox()
      check(box.x > hint.x + hint.width && Math.abs(center(hint) - center(box)) < 1, `${name} 的 ${actionName} 必须留在选择工具栏`)
    }
  }
  const checkGroupGap = async () => {
    const lastConnector = await fieldFor('连接器').locator('.option-card').last().boundingBox()
    const skillsHeader = await fieldFor('Skills').locator('.config-field-heading').boundingBox()
    check(skillsHeader.y - (lastConnector.y + lastConnector.height) >= 36, '连接器与 Skills 之间需要留出分组间距')
  }
  try {
    await tools.waitFor()
    const mcp = fieldFor('连接器')
    const description = '选择智能体直接使用的连接器。'
    const info = mcp.getByRole('button', { name: '连接器说明', exact: true })
    const tooltip = page.locator('.ant-tooltip:visible')
    check(!(await mcp.innerText()).includes(description), '连接器说明须从正文收起')
    await info.hover()
    await tooltip.getByText(description, { exact: true }).waitFor()
    await page.mouse.move(0, 0)
    const summaryInfo = host.getByRole('button', { name: '上下文摘要触发阈值说明', exact: true })
    await summaryInfo.focus()
    await tooltip.getByText('超出此阈值时启用摘要。', { exact: true }).waitFor()
    const summaryInput = host.getByRole('spinbutton', { name: '上下文摘要触发阈值', exact: true })
    check(await summaryInput.inputValue() === '256', '数字输入仍可通过字段标签定位')
    await summaryInfo.blur()
    check(await fieldFor('插件').getByRole('button', { name: '插件说明', exact: true }).count() === 0, '无说明的字段不显示 Info')
    for (const field of [tools, knowledge]) {
      check((await field.innerText()).includes('已选择全部（含新增）'), '默认全部必须在状态位置表达含新增')
      check(await field.getByRole('button', { name: '选择全部', exact: true }).count() === 0, '全部态不应重复显示全选按钮')
      check(await field.getByRole('button', { name: '清空全部', exact: true }).count() === 1, '清空图标必须保留可访问名称')
      check((await field.getByRole('button', { name: '清空全部', exact: true }).innerText()).trim() === '', '清空操作应只显示 × 图标')
    }
    check(await page.evaluate(() => Object.keys(window.__resourceSelection.config.value).length) === 0, '默认值展示不得写入配置覆盖')
    await tools.getByRole('button', { name: '清空全部', exact: true }).click()
    check(await page.evaluate(() => JSON.stringify(window.__resourceSelection.config.value.tools)) === '[]', '清空全部必须提交空数组')
    check((await tools.innerText()).includes('已选择 0 项'), '空选择必须显示计数')
    await tools.getByRole('button', { name: '选择全部', exact: true }).click()
    check(await page.evaluate(() => window.__resourceSelection.config.value.tools) === 'all', '全选必须保留动态全部语义')
    await page.evaluate(() => { window.__resourceSelection.items.value.tools.options.push({ key: 'new-tool', name: '新增工具' }) })
    check((await tools.innerText()).includes('新增工具'), '全部态没有自动包含新增资源')
    await page.evaluate(() => { window.__resourceSelection.config.value.tools = window.__resourceSelection.items.value.tools.options.map(option => option.key) })
    await tools.getByRole('button', { name: '选择全部', exact: true }).waitFor()
    check((await tools.innerText()).includes('已选择 7 项'), '固定列表勾完当前项必须保留计数')
    check(!(await tools.innerText()).includes('已选择全部（含新增）'), '固定全选不能冒充动态全部')
    await tools.getByRole('button', { name: '选择...', exact: true }).click()
    await page.locator('.selection-modal .selection-item').first().click()
    await page.locator('.selection-modal').getByRole('button', { name: /确\s*认/ }).click()
    check(await page.evaluate(() => window.__resourceSelection.config.value.tools.length === 6 && !window.__resourceSelection.config.value.tools.includes('tool-0')), '弹窗调整必须保存固定选择')
    await knowledge.getByRole('button', { name: '清空全部', exact: true }).click()
    await checkPlacement('工具', ['配置'], ['选择全部', '选择...'])
    await checkPlacement('知识库', ['配置'], ['选择全部', '刷新'])
    await checkPlacement('连接器', ['配置', '新增连接器'], ['选择全部', '刷新'])
    await checkPlacement('Skills', ['配置', '创建共享 Skill'], ['选择...'])
    await fieldFor('Skills').getByRole('button', { name: '选择...', exact: true }).click()
    const skillPicker = page.getByRole('dialog', { name: '选择Skills', exact: true })
    check(await skillPicker.getByRole('button', { name: '刷新', exact: true }).isVisible(), '刷新保留在大列表的选择弹窗')
    check(await skillPicker.getByRole('button', { name: /^(配置|创建共享 Skill)$/ }).count() === 0, '配置和创建集中在字段标题')
    await skillPicker.getByRole('button', { name: /取\s*消/ }).click()
    await checkPlacement('预加载 Skills', ['配置'], ['选择全部', '刷新'])
    await checkPlacement('插件', [], ['刷新'])
    await checkGroupGap()
    await host.evaluate(el => { el.scrollTop = 0 })
    await host.screenshot({ path: '/tmp/yuxi-selection-manual.png', animations: 'disabled' })
    await page.evaluate(() => { window.__resourceSelection.config.value.knowledges = ['kb-a', 'hidden-kb'] })
    await knowledge.locator('.option-card').click()
    check(await page.evaluate(() => JSON.stringify(window.__resourceSelection.config.value.knowledges)) === '["hidden-kb"]', '局部编辑必须保留不可见引用')
    await knowledge.getByRole('button', { name: '清空全部', exact: true }).click()
    check(await page.evaluate(() => JSON.stringify(window.__resourceSelection.config.value.knowledges)) === '[]', '清空必须移除不可见引用')
    await knowledge.getByRole('button', { name: '选择全部', exact: true }).click()
    await tools.getByRole('button', { name: '选择全部', exact: true }).click()
    for (const [mode, width] of [['light', 1440], ['dark', 1440], ['light', 1024], ['dark', 1024]]) {
      await page.setViewportSize({ width, height: 900 })
      await page.evaluate(mode => window.__resourceSelection.theme.setTheme(mode), mode)
      await checkPlacement('连接器', ['配置', '新增连接器'], ['选择全部', '刷新'])
      await checkPlacement('Skills', ['配置', '创建共享 Skill'], ['选择...'])
      await checkGroupGap()
      const overflow = await host.evaluate(el => el.scrollWidth > el.clientWidth)
      await host.evaluate(el => { el.scrollTop = 0 })
      check(!overflow, `${mode}/${width} 选择器横向溢出`)
      await page.locator('#resource-selection-check').screenshot({ path: `/tmp/yuxi-selection-${mode}-${width}.png` })
    }
    await page.evaluate(() => { window.__resourceSelection.readonly.value = true })
    check(await host.locator('.resource-heading-actions button, .selection-toolbar button').count() === 0, '只读配置不得展示修改操作')
    check(await info.isEnabled(), '只读配置仍可查看字段说明')
    return { defaultAll: true, clearIcon: true, actionPlacement: true, dynamicAll: true, fixedSelection: true, modalSelection: true, hiddenSelection: true, readonly: true, themes: ['light', 'dark'], widths: [1440, 1024] }
  } finally {
    await page.evaluate(() => {
      const state = window.__resourceSelection
      state.app.unmount(); state.host.remove()
      state.theme.setTheme(state.themeMode)
      if (state.savedTheme === null) localStorage.removeItem('theme')
      else localStorage.setItem('theme', state.savedTheme)
      delete window.__resourceSelection
    })
  }
}
