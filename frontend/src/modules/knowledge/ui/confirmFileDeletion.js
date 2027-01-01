import { h } from 'vue'
import { Modal } from 'ant-design-vue'

/** 同目录的目标共用当前面包屑，根目录的“全部文件”不属于路径。 */
export function confirmFileDeletion({ breadcrumbs, targets, batch, afterClose, onOk }) {
  const directory = breadcrumbs.slice(1).map(item => `/${item.filename}`).join('')
  const folder = targets[0].is_folder
  return Modal.confirm({
    title: batch ? `确认删除选中的 ${targets.length} 个文件？` : folder ? '确认删除文件夹？' : '确认删除文件？',
    content: h('div', [
      h('div', {
        style: { maxHeight: '35vh', overflow: 'auto', overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }
      }, targets.map(file => h('div', `${directory}/${file.filename}`))),
      h('div', folder ? '文件夹内的所有内容也会删除，删除后不可恢复。' : '删除后不可恢复。'),
      h('div', '若删除已有分块，全库图谱和图增强检索将暂停，需管理员重建。')
    ]),
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    afterClose,
    onOk
  })
}
