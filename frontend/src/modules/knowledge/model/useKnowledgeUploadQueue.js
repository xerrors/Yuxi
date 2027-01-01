import { computed, nextTick, ref, watch } from 'vue'

export const MAX_UPLOAD_CONCURRENCY = 10

/** 拥有知识文件上传的并发、请求生命周期与有效文件进度。 */
export function useKnowledgeUploadQueue({
  fileList,
  isSupportedFile,
  getKbId,
  getUploadUrl,
  getAuthHeaders,
  createXhr = () => new XMLHttpRequest()
}) {
  const validFileList = computed(() => fileList.value.filter(isSupportedFile))
  // Set 保留入队顺序，取消时按任务身份移除，不影响同 UID 的新请求。
  const uploadQueue = new Set()
  const activeUploads = new Set()
  const uploadTaskStatus = ref({})
  const uploadTaskProgress = ref({})

  const totalUploadCount = computed(() => validFileList.value.length)
  const validUidSet = computed(
    () => new Set(validFileList.value.map((file) => file.uid).filter(Boolean))
  )
  const counts = computed(() => {
    const totals = { queued: 0, uploading: 0, done: 0, error: 0 }
    for (const uid of validUidSet.value) {
      const status = uploadTaskStatus.value[uid]
      if (status) totals[status] += 1
    }
    return totals
  })
  const queuedUploadCount = computed(() => counts.value.queued)
  const uploadingUploadCount = computed(() => counts.value.uploading)
  const successUploadCount = computed(() => counts.value.done)
  const failedUploadCount = computed(() => counts.value.error)
  const hasPendingUploads = computed(() => queuedUploadCount.value + uploadingUploadCount.value > 0)

  const overallUploadProgress = computed(() => {
    const total = totalUploadCount.value
    if (!total) {
      return 0
    }
    let sum = 0
    for (const uid of validUidSet.value) {
      sum += uploadTaskProgress.value[uid] || 0
    }
    return Math.round(sum / total)
  })

  const showAggregateProgress = computed(() => totalUploadCount.value >= MAX_UPLOAD_CONCURRENCY)

  function reset() {
    uploadQueue.clear()
    for (const task of activeUploads) task.cancel()
    activeUploads.clear()
    uploadTaskStatus.value = {}
    uploadTaskProgress.value = {}
  }

  watch(fileList, (newFileList) => {
    const remaining = new Set(newFileList.map((file) => file.uid))
    for (const task of uploadQueue) {
      if (!remaining.has(task.options.file.uid)) uploadQueue.delete(task)
    }
    for (const task of activeUploads) {
      if (!remaining.has(task.options.file.uid)) task.cancel()
    }
    for (const uid of Object.keys(uploadTaskStatus.value)) {
      if (remaining.has(uid)) continue
      delete uploadTaskStatus.value[uid]
      delete uploadTaskProgress.value[uid]
    }
  })

  const customRequest = (options) => {
    const fileUid = options.file?.uid
    if (fileUid) {
      uploadTaskStatus.value[fileUid] = 'queued'
      uploadTaskProgress.value[fileUid] = 0
    }

    const task = { options }
    uploadQueue.add(task)
    processUploadQueue()

    return {
      abort: () => {
        if (uploadQueue.delete(task) && fileUid) uploadTaskStatus.value[fileUid] = 'error'
        task.cancel?.()
      }
    }
  }

  const processUploadQueue = () => {
    for (const task of uploadQueue) {
      if (activeUploads.size >= MAX_UPLOAD_CONCURRENCY) break
      uploadQueue.delete(task)
      activeUploads.add(task)
      runUploadTask(task)
        .catch(() => {
          // 错误已经在 runUploadTask 内处理，这里只保证队列继续消费
        })
        .finally(() => {
          if (activeUploads.delete(task)) processUploadQueue()
        })
    }
  }

  const runUploadTask = (task) => {
    const { file, onProgress, onSuccess, onError } = task.options
    const fileUid = file?.uid

    if (fileUid) {
      uploadTaskStatus.value[fileUid] = 'uploading'
    }

    return new Promise((resolve, reject) => {
      let settled = false

      /** 只将当前请求的真实失败投影给上传组件。 */
      function fail(error, failedFile) {
        if (settled) return
        settled = true
        if (fileUid) {
          uploadTaskStatus.value[fileUid] = 'error'
        }
        reject(error)
        onError(error, failedFile)
      }

      task.cancel = () => {
        if (settled) return
        settled = true
        if (fileUid) {
          uploadTaskStatus.value[fileUid] = 'error'
        }
        // 原生 abort 同步触发事件，先结束请求以保持主动取消静默。
        resolve()
        task.xhr?.abort()
      }

      try {
        const formData = new FormData()
        formData.append('file', file, file.name)

        const currentKbId = getKbId()
        if (!currentKbId) {
          throw new Error('Knowledge base ID is missing')
        }

        const xhr = createXhr()
        task.xhr = xhr
        xhr.open('POST', getUploadUrl(currentKbId))

        const headers = getAuthHeaders()
        for (const [key, value] of Object.entries(headers)) {
          xhr.setRequestHeader(key, value)
        }

        xhr.upload.onprogress = (event) => {
          if (settled || !event.lengthComputable) return
          const percent = Math.min(100, (event.loaded / event.total) * 100)
          if (fileUid) {
            uploadTaskProgress.value[fileUid] = percent
          }
          onProgress({ percent })
        }

        xhr.onload = () => {
          if (settled) return
          if (xhr.status >= 200 && xhr.status < 300) {
            let response
            try {
              response = JSON.parse(xhr.responseText)
            } catch (error) {
              fail(error)
              return
            }
            settled = true
            if (fileUid) {
              uploadTaskStatus.value[fileUid] = 'done'
              uploadTaskProgress.value[fileUid] = 100
            }
            resolve()
            onSuccess(response, xhr)
            return
          }

          let errorResp
          try {
            errorResp = JSON.parse(xhr.responseText || '{}')
          } catch {
            errorResp = {}
          }
          file.response = errorResp
          fail(new Error(errorResp.detail || 'Upload failed'), file)
        }

        xhr.onerror = (errorEvent) => fail(errorEvent)
        xhr.onabort = () => fail(new Error('Upload aborted'))
        xhr.send(formData)
      } catch (error) {
        // Ant 的受控 fileList 经 Vue 刷新后才可见；同步失败不能早于列表装配。
        nextTick(() => fail(error))
      }
    })
  }

  return {
    validFileList,
    uploadTaskStatus,
    totalUploadCount,
    queuedUploadCount,
    uploadingUploadCount,
    successUploadCount,
    failedUploadCount,
    hasPendingUploads,
    overallUploadProgress,
    showAggregateProgress,
    customRequest,
    reset
  }
}
