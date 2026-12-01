import assert from 'node:assert/strict'
import test from 'node:test'
import {
  Activity,
  AppWindow,
  BookOpenText,
  CalendarDays,
  ClipboardCheck,
  Contact,
  EthernetPort,
  FileCode,
  FileText,
  HardDrive,
  Image,
  ListTodo,
  Mail,
  MessageSquare,
  NotebookPen,
  PanelsTopLeft,
  PenTool,
  Presentation,
  Sheet,
  ShieldCheck,
  Target,
  Video,
  WandSparkles,
  Workflow
} from '@lucide/vue'
import { getToolIcon } from '../../src/modules/session/model/toolIcons.js'
import { getSkillIcon } from '../../src/shared/lib/skill_icon_utils.js'

test('技能图标识别完整的用途和文件格式别名', () => {
  const cases = {
    'lark-approval': ClipboardCheck,
    'app-builder': AppWindow,
    'lark-calendar': CalendarDays,
    'lark-contact': Contact,
    'lark-doc': FileText,
    'lark-drive': HardDrive,
    'lark-event': Activity,
    'lark-im': MessageSquare,
    'Lark_IM.send': MessageSquare,
    'lark-mail': Mail,
    'lark-markdown': FileCode,
    'lark-meeting': Video,
    'lark-note': NotebookPen,
    'lark-okr': Target,
    'lark-openapi-explorer': EthernetPort,
    'oauth-login': ShieldCheck,
    'lark-sheets': Sheet,
    'lark-skill-maker': Workflow,
    'lark-slides': Presentation,
    'lark-task': ListTodo,
    'lark-whiteboard': PenTool,
    'lark-wiki': BookOpenText,
    'lark-workflow-meeting-summary': Workflow,
    'minimax-docx': FileText,
    'minimax-pdf': FileText,
    'minimax-xlsx': Sheet,
    'pptx-generator': Presentation,
    'Export to PowerPoint': Presentation,
    'image-resize': Image
  }

  for (const [slug, icon] of Object.entries(cases)) {
    assert.equal(getSkillIcon(slug), icon, slug)
  }
})

test('用途别名不匹配词内片段，歧义词保留通用图标', () => {
  for (const slug of [
    'minimax',
    'simple',
    'importer',
    'im2',
    'docstring',
    'mailbox',
    'driveway',
    'slideshare',
    'lark-apps',
    'lark-base',
    'lark-shared',
    'forecasting-base',
    'database-admin'
  ]) {
    assert.equal(getSkillIcon(slug), WandSparkles, slug)
  }
})

test('工具精确映射优先，其他工具按完整词段匹配', () => {
  assert.equal(getToolIcon('browser_read'), FileText)
  assert.equal(getToolIcon('browser_snapshot'), PanelsTopLeft)
  assert.equal(getToolIcon('lark_im_send'), MessageSquare)
  assert.equal(getToolIcon('export_to_pptx'), Presentation)
  assert.equal(getToolIcon('importer'), null)
  assert.equal(getToolIcon('constructor'), null)
})
