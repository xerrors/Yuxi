import { getPreviewFileExtension } from '@/shared/lib/file_preview'

export const formatFileSize = (bytes, binaryUnits = false) => {
  if (bytes === 0 || bytes === '0') return '0 B'
  if (!bytes) return '-'
  const k = 1024
  const sizes = binaryUnits
    ? ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB', 'ZiB', 'YiB']
    : ['B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB', 'ZB', 'YB']
  const i = Math.floor(Math.log(bytes) / Math.log(k))
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i]
}

export const getDisplayFileName = (pathOrName, fallback = '文件') => {
  const value = String(pathOrName || '').trim()
  if (!value) return fallback
  return value.split('/').pop() || value || fallback
}

/** 文件名由调用方决定。等浏览器处理下载点击后，释放本次下载专用的地址。 */
export const downloadBlob = (blob, filename) => {
  const link = document.createElement('a')
  const url = URL.createObjectURL(blob)
  try {
    link.href = url
    link.download = filename
    link.hidden = true
    document.body.appendChild(link)
    link.click()
  } finally {
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 0)
  }
}

// 从 Content-Disposition 提取 UTF-8 文件名，并在解码失败时回退到普通 filename。
export const parseDownloadFilename = (contentDisposition) => {
  if (!contentDisposition) return ''

  const utf8Match = contentDisposition.match(/filename\*=UTF-8''([^;]+)/i)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1])
    } catch (error) {
      console.warn('解析 UTF-8 文件名失败:', error)
    }
  }

  const filenameMatch = contentDisposition.match(/\bfilename\s*=\s*(?:(["'])(.*?)\1|([^;\n]*))/i)
  const filename = filenameMatch?.[2] || filenameMatch?.[3]?.trim() || ''
  if (!filename) return ''

  try {
    return decodeURIComponent(filename)
  } catch (error) {
    console.warn('解析文件名失败:', filename, error)
    return filename
  }
}

/** 下载接口返回的文件，响应头中没有文件名时沿用页面上的名称。 */
export const downloadResponse = async (response, fallbackName) => {
  const filename = parseDownloadFilename(response.headers.get('content-disposition')) || fallbackName
  downloadBlob(await response.blob(), filename)
}

export const getFileExtensionLabel = (pathOrName) => {
  const extension = getPreviewFileExtension(pathOrName).replace(/^\./, '')
  return extension ? extension.toUpperCase() : ''
}

export const getMimeSubtypeLabel = (mimeType) => {
  const subtype = String(mimeType || '')
    .split('/')
    .pop()
    ?.trim()
  return subtype ? subtype.toUpperCase() : ''
}

export const normalizeAttachmentPreview = (attachment) => {
  const draft = attachment?.object === 'file'
  const name = getDisplayFileName(
    (draft ? attachment.filename : attachment?.file_name) || attachment?.name || attachment?.path,
    '附件'
  )
  const fileId = draft ? attachment.id : attachment?.file_id || attachment?.path || name
  const fileType = String((draft ? attachment.mime_type : attachment?.file_type) || '')
  const sizeLabel = formatFileSize(draft ? attachment.bytes : attachment?.file_size)
  const typeLabel = getFileExtensionLabel(name) || getMimeSubtypeLabel(fileType) || '文件'

  return {
    raw: attachment,
    fileId,
    name,
    previewUrl: attachment?.original_artifact_url || attachment?.artifact_url || '',
    meta: [typeLabel, sizeLabel === '-' ? '' : sizeLabel].filter(Boolean).join(' · ')
  }
}

export const normalizeAttachmentPreviews = (attachments) => {
  if (!Array.isArray(attachments)) return []
  return attachments.map(normalizeAttachmentPreview).filter((attachment) => attachment.fileId)
}
