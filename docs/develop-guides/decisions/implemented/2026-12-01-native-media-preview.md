# 文件预览使用浏览器原生播放器

## 简介

会话工作区要在预览区播放音视频，工作区、个人空间和会话产物共用有权限检查的预览读取流程：复用现有媒体类型识别，返回获授权的原件，前端用浏览器原生控件播放，切换文件或离开时停止播放并清除媒体源。不做范围传输和转码，沿用 30 MiB 上限，兼容性取决于浏览器解码；解码失败给出提示，下载仍走原文件入口。

状态：implemented
类型：feature
Owner：backend/yuxi/infrastructure/file_preview.py

## 问题

会话工作区可以打开音视频文件标签，用户需要在预览区域播放文件。工作区文件、个人空间文件和会话产物共用有权限检查的预览读取流程。

## 决策

### 实现方案

文件预览复用 [现有媒体类型识别](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/shared/files.py)，按音频或视频类型返回获授权的二进制原件。HTTP 将原件标为附件。前端通过既有鉴权请求读取响应，创建对象 URL，并在 [共用预览组件](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/workspace/AgentFilePreview.vue) 内用浏览器原生控件播放。预览缓存继续拥有对象 URL，播放器在切换文件、隐藏会话侧栏、切换个人空间设备页或离开文件区时停止播放并清除媒体源。解码失败时在内容区显示提示，下载继续使用原文件入口。

## 替代方案

独立流式端点支持按范围传输大文件，需要增设带鉴权的范围请求及其生命周期。转码服务可以扩大编码覆盖，需要额外的计算和临时存储。现有预览读取足以支持浏览器可解码的常见格式。

## 后果

音视频复用既有 30 MiB 预览读取上限。兼容性取决于容器、编码和浏览器的解码支持。用户仍可下载原文件。

## 验证

[Viewer 与产物 HTTP 集成测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_chat_router.py)核对原件、媒体类型、独立下载和未授权访问。Chrome 使用合成 MP3、WAV、H.264 MP4 和 VP9 WebM 验证原生按钮可播放并暂停，检查切换与关闭后的实际播放器状态，并用损坏的 MP3 验证错误提示和下载原件。
