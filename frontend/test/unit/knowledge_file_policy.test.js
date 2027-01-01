import assert from 'node:assert/strict'
import test from 'node:test'

import {
  canDeleteFile,
  canDownloadFile,
  canIndexFile,
  canOpenFileDetail,
  canPreviewChunks,
  canReindexFile,
  getDefaultDetailView,
  getFilePrimaryAction,
  isTerminalFileFailure
} from '../../src/modules/knowledge/model/knowledge_file_policy.js'

test('分块预览使用已发布结果，首次失败与重建失败有不同的阅读能力', () => {
  for (const status of ['indexing', 'error_indexing']) {
    assert.equal(canPreviewChunks({ status, has_active_chunks: true, chunk_count: 0 }), true)
    assert.equal(canPreviewChunks({ status, has_active_chunks: false }), false)
  }
  assert.equal(canPreviewChunks({ status: 'indexed', has_active_chunks: false }), false)
  const legacy = { status: 'uploaded', has_active_chunks: true, has_original_file: false, has_parsed_markdown: false }
  assert.equal(canOpenFileDetail(legacy), true)
  assert.equal(getDefaultDetailView(legacy), 'chunks')
})

test('等待和处理中的文件都不能删除', () => {
  for (const status of ['waiting', 'processing', 'parsing', 'indexing']) {
    assert.equal(canDeleteFile({ status }), false)
  }
  assert.equal(canDeleteFile({ status: 'uploaded' }), true)
})

test('failed 与 error_indexing 一样可以重试入库，文件夹 done 不可入库', () => {
  const failed = { status: 'failed', is_folder: false }
  assert.equal(canIndexFile(failed), true)
  assert.equal(getFilePrimaryAction(failed).type, 'index')
  assert.equal(canReindexFile(failed), false)
  assert.equal(getFilePrimaryAction({ status: 'error_indexing' }).type, 'index')
  assert.equal(canIndexFile({ status: 'done' }), true)
  assert.equal(canReindexFile({ status: 'done' }), true)
  assert.equal(canIndexFile({ status: 'failed', is_folder: true }), false)
  assert.equal(canIndexFile({ status: 'done', is_folder: true }), false)
  assert.equal(getFilePrimaryAction({ status: 'done', is_folder: true }), null)
  assert.equal(canDownloadFile(failed), true)
  assert.equal(canDownloadFile({ status: 'error_indexing' }), true)
  assert.equal(canDownloadFile({ status: 'failed', is_folder: true }), false)
  assert.equal(canDownloadFile({ status: 'failed', file_type: 'url' }), false)
})

test('isTerminalFileFailure 只覆盖已经结束的失败状态', () => {
  assert.equal(isTerminalFileFailure({ status: 'error_parsing' }), true)
  assert.equal(isTerminalFileFailure({ status: 'error_indexing' }), true)
  assert.equal(isTerminalFileFailure({ status: 'failed' }), true)
  assert.equal(isTerminalFileFailure({ status: 'parsing' }), false)
  assert.equal(isTerminalFileFailure({ status: 'indexing' }), false)
  assert.equal(isTerminalFileFailure({ status: 'failed', is_folder: true }), false)
})
