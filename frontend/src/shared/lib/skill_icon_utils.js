import {
  Activity,
  AppWindow,
  BookOpenText,
  CalendarCheck,
  CalendarDays,
  ChartNoAxesCombined,
  ClipboardCheck,
  Computer,
  Contact,
  EthernetPort,
  FileCode,
  FileText,
  FlaskConical,
  Globe,
  HardDrive,
  Image,
  LayoutDashboard,
  ListTodo,
  Mail,
  MessageSquare,
  Microscope,
  NotebookPen,
  PanelsTopLeft,
  Paintbrush,
  PenTool,
  Presentation,
  Search,
  Sheet,
  ShieldCheck,
  Target,
  Video,
  WandSparkles,
  Workflow
} from '@lucide/vue'

const EXTENSION_ICON_RULES = [
  { keywords: ['abridge'], icon: Computer },
  { keywords: ['tencent meeting', '腾讯会议'], icon: Video },
  { keywords: ['weknora'], icon: Search },
  { keywords: ['mysql reporter'], icon: ChartNoAxesCombined },
  { keywords: ['chat widgets'], icon: LayoutDashboard },
  { keywords: ['auth', 'authentication', 'oauth'], icon: ShieldCheck },
  { keywords: ['app builder'], icon: AppWindow },
  { keywords: ['workflow', 'workflows', 'skill builder', 'skill maker'], icon: Workflow },
  { keywords: ['browser', 'browsers', 'playwright'], icon: PanelsTopLeft },
  { keywords: ['slides', 'slideshow', 'ppt', 'pptx', 'powerpoint', 'presentation', 'presentations'], icon: Presentation },
  { keywords: ['attendance', '考勤'], icon: CalendarCheck },
  { keywords: ['approval', 'approvals'], icon: ClipboardCheck },
  { keywords: ['calendar', 'calendars', 'agenda'], icon: CalendarDays },
  { keywords: ['contact', 'contacts', 'address book'], icon: Contact },
  { keywords: ['drive', 'cloud storage'], icon: HardDrive },
  { keywords: ['mail', 'email', 'emails', 'smtp'], icon: Mail },
  { keywords: ['im', 'instant messaging', 'chat', 'messaging'], icon: MessageSquare },
  { keywords: ['meeting', 'meetings', 'video', 'videos'], icon: Video },
  { keywords: ['event', 'events', 'webhook', 'webhooks'], icon: Activity },
  { keywords: ['note', 'notes', 'notebook', 'notebooks'], icon: NotebookPen },
  { keywords: ['okr', 'okrs'], icon: Target },
  { keywords: ['task', 'tasks', 'todo', 'todos'], icon: ListTodo },
  { keywords: ['whiteboard', 'whiteboards'], icon: PenTool },
  { keywords: ['markdown'], icon: FileCode },
  { keywords: ['document', 'documents', 'pdf', 'doc', 'docx', 'docs', 'wps'], icon: FileText },
  { keywords: ['knowledge', 'deepwiki', 'wiki', '知识库'], icon: BookOpenText },
  { keywords: ['xlsx', 'xls', 'excel', 'sheet', 'sheets', 'spreadsheet', 'spreadsheets', 'csv'], icon: Sheet },
  { keywords: ['design'], icon: Paintbrush },
  { keywords: ['research'], icon: Microscope },
  { keywords: ['image', 'images'], icon: Image },
  { keywords: ['api', 'openapi'], icon: EthernetPort },
  { keywords: ['web', 'html'], icon: Globe },
  { keywords: ['test', 'tests', 'testing'], icon: FlaskConical }
]

/** 按名称或稳定标识的完整词段匹配扩展用途图标。 */
export const getSkillIcon = (slug, defaultIcon = WandSparkles) => {
  const normalizedSlug = String(slug || '').toLowerCase()
  const words = ` ${normalizedSlug.replace(/[^\p{L}\p{N}]+/gu, ' ')} `
  return (
    EXTENSION_ICON_RULES.find((rule) =>
      rule.keywords.some((keyword) =>
        // 保留已有中文别名在连续中文名称中的识别。
        /^\p{Script=Han}/u.test(keyword)
          ? normalizedSlug.includes(keyword)
          : words.includes(` ${keyword} `)
      )
    )?.icon || defaultIcon
  )
}
