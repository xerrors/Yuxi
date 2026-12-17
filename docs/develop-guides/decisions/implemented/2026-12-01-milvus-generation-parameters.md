# Milvus 按活动代次绑定文件清单

## 简介

Milvus 检索截取 top-k 前要限定文件和活动代次：文件 ID 写成表达式字面量会随文件数变长，只留代次条件又会让已删除文件的残留排在首位。改为按代次构造成员条件，文件 ID 走表达式模板参数，空集合用恒假条件。现有集合无需迁移；代价是表达式随代次数变长，绑定值传输量仍受 RPC 消息大小限制。

状态：implemented
类型：bug-fix
Owner：backend/yuxi/modules/knowledge/implementations/milvus.py

## 问题

检索在 Milvus 截取 top-k 前需要限定文件和活动代次。把文件 ID 写成表达式字面量，使相同代次的文件越多，解析的文本越长。若仅保留代次条件，已删除文件的同代次残留可能排在首位，最后的 PostgreSQL 来源核验只能丢弃该命中。

## 决策

### 实现方案

[文件仓储](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/knowledge/repositories/files.py)按知识库读取未删除文件及其活动代次，排除文件夹及已删除知识库。[Milvus 检索](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/knowledge/implementations/milvus.py)按代次构造正向成员条件，每组文件 ID 通过 PyMilvus 的表达式模板参数发送。向量与 BM25 检索、混合检索的两个子请求及图候选复核均使用该约束。空集合使用恒假条件。结果正文和来源仍从 PostgreSQL 回读。

## 替代方案

省略多数代次的文件清单会放行没有 PostgreSQL 文件记录的投影。新增 Milvus 活动标记需要迁移已有集合，并在删除或发布代次时维护跨存储一致性。

## 后果

活动范围的表达式长度随不同代次数增长。绑定值的传输量仍随可见文件数增长，受 RPC 消息大小限制。现有集合无需迁移，检索窗口和通道打分保持原有设置。

## 验证

[表达式单测](https://github.com/xerrors/Yuxi/blob/main/backend/test/unit/knowledge/test_milvus_text_search.py)在两种代次中追加 4096 个文件，核对表达式保持相同、绑定值完整及空库行为。[检索 E2E](https://github.com/xerrors/Yuxi/blob/main/backend/test/e2e/test_milvus_text_retrieval_e2e.py)用真实 Milvus 建立高分残留，在向量、关键词和混合通道的单条窗口内核对 HTTP 返回的文件和正文。
