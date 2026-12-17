# 图检索在 Neo4j 限制子图，在独立线程执行 PageRank

## 简介

图检索和评估都要对可见子图跑个性化 PageRank，同步排序占住请求的事件循环，只在 Python 里裁剪仍要传输全部采样结果。当时改为先取一至两跳路径，由 Neo4j 在预算内去重保留节点和关系，排序交给独立的有界线程卸载，每个事件循环最多两个排序任务。Neo4j 仍要在预算内收集候选项，入选边之间没有固定顺序。

状态：implemented
类型：bug-fix
Owner：backend/yuxi/modules/knowledge/graphs/service.py

## 问题

Milvus 图检索和评估都通过图服务对可见子图运行个性化 PageRank。同步排序会占用请求的事件循环。仅在 Python 中裁剪子图时，驱动仍需接收和解码全部采样结果。

## 决策

### 实现方案

图服务先取至多 `4 × max_nodes` 条一至两跳路径，再由 Neo4j 在这批路径内裁剪：

- 节点去重后最多保留 `max_nodes` 个，按节点首次出现的路径序号和路径内位置截断，使一条路径上的种子与邻居能够一起进入预算。
- 关系也只取自同一批路径，两个端点都必须保留，最多返回 `2 × max_nodes` 条。
- 没有入选关系时仍返回入选节点。

图服务继续使用 PostgreSQL 检查来源可见性，再将排序交给单独的有界线程卸载。每个事件循环最多同时执行两个排序任务。

## 替代方案

- 在协程内执行 PageRank 会延迟同一事件循环中的其他请求。与 Neo4j 查询共用并发额度会让排序占用读取容量。
- 优先保留全部种子会在种子数达到节点预算时挤掉用于召回的正文。
- 仅在 Python 截断不能限制 Bolt 传输量。对保留节点重新匹配关系会纳入采样范围之外的关系，平行边也可能超过预算。

## 后果

Neo4j 仍需在路径预算内收集候选项。采样路径之间和入选边之间没有固定顺序。可见性过滤可能进一步减少排序输入。

## 验证

100 个种子各连一个可见正文、节点预算为 100 时，图检索返回 50 个具有正分的正文。

`test_seed_subgraph_wire_budget` 直接读取 Neo4j 驱动记录，覆盖保留单个种子、边数恰好达限和超出一条的情况。`test_seed_subgraph_keeps_only_sampled_relationships` 验证两跳端点的自环不会进入结果。`test_ppr_ranking_runs_outside_event_loop` 核对排序的执行线程，`test_graph_ppr_ranks_chunk_nodes_from_seed_entities` 核对排序结果。
