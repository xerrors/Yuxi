import { formatMentionToken } from './mention_token.js'

function resourceItem(type, value, { name, description }, extra) {
  if (!value && !name) return null
  const label = name || value
  return {
    value: value || label,
    label,
    type,
    description: description || '',
    tokenLabel: formatMentionToken(type, label),
    ...extra
  }
}

/** 目录或附件变化时构造候选，输入关键词只筛选已构造的条目。 */
export function buildMentionResourceItems(mention = {}) {
  const { files = [], knowledgeBases = [], mcps = [], plugins = [], skills = [], agents = [] } = mention
  const canMentionAgents = plugins.some((plugin) => plugin.id === 'session-cooperation')

  return {
    files: files
      .map(({ path }) => path && resourceItem('file', path, { name: path.split('/').pop(), description: path }))
      .filter(Boolean),
    agents: (canMentionAgents ? agents : [])
      .map((agent) => resourceItem('agent', agent.agent_id, agent, { icon: agent.icon || '' }))
      .filter(Boolean),
    knowledgeBases: knowledgeBases
      .map((kb) => resourceItem('knowledge', kb.name, kb, { resourceId: kb.kb_id, kbType: kb.kb_type }))
      .filter(Boolean),
    mcps: mcps.map((mcp) => resourceItem('mcp', mcp.slug, mcp)).filter(Boolean),
    plugins: plugins.map((plugin) => resourceItem('plugin', plugin.id, plugin)).filter(Boolean),
    skills: skills.map((skill) => resourceItem('skill', skill.slug, skill)).filter(Boolean)
  }
}
