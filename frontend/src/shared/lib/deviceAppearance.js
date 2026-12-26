import { Computer, Server, Smartphone, createLucideIcon } from '@lucide/vue'

const Chrome = createLucideIcon('Chrome', [
  ['circle', { cx: 12, cy: 12, r: 10 }],
  ['circle', { cx: 12, cy: 12, r: 4 }],
  ['path', { d: 'M12 8h9.16M8.54 14 3.96 6.07M15.46 14l-4.58 7.93' }]
])

const IMac = createLucideIcon('IMac', [
  ['rect', { x: 2, y: 3, width: 20, height: 14, rx: 2 }],
  ['path', { d: 'M2 13h20M12 17v4M8 21h8' }]
])

const MonitorPc = createLucideIcon('MonitorPc', [
  ['rect', { x: 2, y: 5, width: 12, height: 11, rx: 2 }],
  ['path', { d: 'M8 16v4M5 20h6' }],
  ['rect', { x: 17, y: 4, width: 5, height: 16, rx: 1 }],
  ['path', { d: 'M19.5 8h.01' }]
])

const desktopCapabilities = ['screen', 'input', 'shell', 'files']

/** 浏览器接入为 Chrome 扩展，电脑图标只依据远端平台，不猜测名称。 */
function platformAppearance(device) {
  if (device.kind === 'browser') return { icon: Chrome, platformLabel: 'Chrome · 浏览器', supported: ['browser'] }
  const platform = device.platform?.trim() || ''
  if (/^(macos|mac os(?: x)?|darwin)(\b|$)/i.test(platform))
    return { icon: IMac, platformLabel: 'macOS · 电脑', supported: desktopCapabilities }
  if (/^(windows|win32|win64)(\b|$)/i.test(platform))
    return { icon: MonitorPc, platformLabel: 'Windows · 电脑', supported: desktopCapabilities }
  if (/^linux(\b|$)/i.test(platform))
    return { icon: Server, platformLabel: 'Linux · 电脑', supported: ['shell', 'files'] }
  if (/^android(\b|$)/i.test(platform))
    return { icon: Smartphone, platformLabel: 'Android · 设备', supported: ['screen', 'input', 'files'] }
  return { icon: Computer, supported: [], platformLabel: platform ? `${platform} · 电脑` : '电脑' }
}

/** aBridge 0.5.7 的只读列表省略能力，Yuxi 将其补为空数组。平台支持范围仅用于展示。 */
export function deviceAppearance(device) {
  const { icon, platformLabel, supported } = platformAppearance(device)
  const inferred = !device.capabilities?.length
  return { icon, platformLabel, inferred, capabilityKeys: inferred ? supported : device.capabilities }
}

/** 暂停授权优先于设备的网络状态。 */
export function deviceStatusLabel(device) {
  if (device.paused) return '已暂停'
  return device.status === 'online' ? '在线' : '离线'
}
