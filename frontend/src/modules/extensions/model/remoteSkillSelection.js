import { computed, reactive, watch } from 'vue'

/** 每个标签单独管理查询与选择。仓库地址只取拉取时的值，不能用提交时的输入代替。 */
export function createRemoteSkillList({ query = '', search = false } = {}) {
  let revision = 0
  const list = reactive({
    query,
    filter: '',
    items: [],
    selected: new Set(),
    loading: false,
    visible: computed(() => {
      const keyword = list.filter.trim().toLowerCase()
      if (!keyword) return list.items
      return list.items.filter((item) =>
        item.name.toLowerCase().includes(keyword) || item.description?.toLowerCase().includes(keyword)
      )
    }),
    clear,
    load,
    toggle,
    selectAll,
    resetSelection
  })

  function clear() {
    revision++
    list.loading = false
    list.items = []
    list.filter = ''
    list.selected.clear()
  }

  function resetSelection() {
    list.selected = new Set(list.items.length === 1 ? list.items : [])
  }

  async function load(fetchSkills) {
    const input = list.query.trim()
    if (!input || list.loading) return
    const current = ++revision
    list.loading = true
    try {
      const result = await fetchSkills(input)
      if (revision !== current) return
      // 上游搜索可能重复返回同一个技能。同名但来源不同的条目需要分别保留。
      const unique = new Map()
      for (const item of result?.data || []) {
        const source = search ? item.source : input
        const key = JSON.stringify([source, item.name])
        if (!unique.has(key)) unique.set(key, search ? item : { ...item, source })
      }
      list.items = [...unique.values()]
      resetSelection()
      return list.items.length
    } catch (error) {
      if (revision === current) throw error
    } finally {
      if (revision === current) list.loading = false
    }
  }

  function toggle(item) {
    if (!list.selected.delete(item)) list.selected.add(item)
  }

  function selectAll(invert = false) {
    list.selected = new Set(list.visible.filter((item) => !invert || !list.selected.has(item)))
  }

  watch(() => list.query.trim(), clear, { flush: 'sync' })
  return list
}

/** 同名技能可能来自不同仓库。按来源分组，组内沿用勾选顺序。 */
export function groupRemoteSkills(selected) {
  const groups = new Map()
  for (const item of selected) {
    const { source, name } = item
    if (!groups.has(source)) groups.set(source, { source, skills: [], skillDetails: [] })
    const group = groups.get(source)
    group.skills.push(name)
    group.skillDetails.push({ ...item, slug: name })
  }
  return [...groups.values()]
}
