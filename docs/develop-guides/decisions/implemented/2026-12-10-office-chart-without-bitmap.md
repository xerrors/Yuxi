# Office 图表无位图不视为缺图

状态：implemented
类型：bug-fix
Owner：backend/yuxi/infrastructure/document_parsing/parser.py

## 问题

PPTX/XLSX 中的原生图表被 Docling 生成为没有图像数据的 picture，图表数据放在 `meta.tabular_chart`，并已作为表格写入 Markdown。Office 资源完整性检查把它当作缺失图片，拒绝整篇文档，正文和图表数据都无法入库。

## 决策

Office 转换遍历 picture 时，没有图像数据但带有 `tabular_chart` 的 picture 按顺序消耗其 Markdown 图片占位，不保存图片；图表标题和数据表保留。其他缺少图像数据的 picture 仍使解析失败。

## 替代方案

- 保持现状：含图表的 Office 文件整篇失败，不采用。
- 跳过所有缺少 image 的 picture：会掩盖真实资源缺失，不采用。
- 渲染图表为位图：需要额外渲染依赖，超出本次修复范围，不采用。

## 后果

图表以 Docling 提取的数据表形式入库，不提供图表的视觉图片。判断依赖固定 Docling 版本的 `tabular_chart` 元数据，升级时需运行图表回归。

## 验证

- `test_office_chart_without_bitmap_keeps_text_and_following_image`：PPTX 图表后接真实图片、XLSX 图表两例，校验无残留占位、图表数据保留，后续图片对应 `figure-002.png` 且位于图表之后。恢复原实现时该测试因“Office 图片缺少图像数据: 0”失败。
