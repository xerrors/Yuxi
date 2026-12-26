/** 平台特有的控制台入口与授权指引。凭据、连接状态和配对流程共用同一界面。 */
export const assistantChannels = [
  {
    key: 'feishu',
    name: '飞书',
    consoleUrl: 'https://open.feishu.cn/app',
    accountLabel: 'App ID',
    accountHint: 'cli_…',
    secretLabel: 'App Secret',
    setup: '创建企业自建应用，开启机器人能力。开通以下两项应用权限，再填写凭据绑定。',
    permissions: ['im:message.p2p_msg:readonly', 'im:message:send_as_bot'],
    auth: '只需应用授权，无需个人 OAuth 或 CLI。',
    subscription: '连接建立后，在「事件与回调」选择长连接，订阅「接收消息」im.message.receive_v1，发布应用并确认自己在可用范围内。'
  }
]
