# 认识 Yuxi

Yuxi（语析）是可私有部署的知识智能体平台。知识库检索、知识图谱和智能体编排都在同一个工作区里完成，文件产物也在其中。只需要单文档聊天时，Yuxi 的能力会偏多。

## 用内部资料回答问题

Milvus 知识库支持上传、解析、分块和索引，提供向量、关键词和混合检索。引用保留文件身份和行范围，可回到来源核对，见[知识库机制](../mechanisms/knowledge-base.md#各存储负责什么)。检索质量用[知识库评估](./evaluation.md)量化，不代替人工验收。

飞书、Dify、Notion 是只读连接器，按管理员配置的凭据在线查询，不同步源文档。飞书可搜索指定知识空间并在线阅读受支持的新版普通文档；Dify 和 Notion 只提供检索。

知识图谱只支持 Milvus 知识库；智能体只能选择当前用户有权限的知识库，见[知识图谱](../advanced/knowledge-base-graph.md)。

## 让智能体完成多步骤工作

智能体是模型、提示词、工具、知识库、Skills 和 MCP 的可复用配置，新建后默认私有，管理员可创建共享智能体，见[智能体配置](../agents/agents-config.md)。

Session 是一次长期对话，拥有独立上下文和输入队列。Workdir 是 Project 绑定的持久目录，执行环境回收后文件仍保留。智能体可读写 Workdir、执行沙盒命令、搜索网页、请求用户审批或创建协作会话。网络搜索需管理员先配置供应商，未配置的能力不会进入本次运行的工具集合。协作成员共享同一个 Workdir，见[会话协作](../agents/session-cooperation.md)。

## 默认部署需要什么

开发和单机部署用 Docker Compose。默认沙盒是 Container：每个会话按需创建临时容器，空闲后回收，Workdir 和个人 Skill 保留。容器默认不联网，与宿主共享内核，只适合单租户和可信代码，见[Container 沙盒](../advanced/container-sandbox.md)。

需要 VM 隔离和持久用户环境时显式选择 Cube。Cube 要求一台 Linux/KVM 执行节点，不可用时不会自动切换。观看和接管沙盒浏览器只有 Cube 提供，见[沙盒配置与运维](../advanced/sandbox-operations.md#打开沙盒浏览器)。

默认部署不需要 GPU，文档解析默认用本地 RapidOCR；只使用云端 OCR 时，文件会发给云服务商，也可自托管，见[文档处理与 OCR](../advanced/document-processing.md)。

## 团队与外部接入

只有超级管理员能维护模型供应商；普通用户可以管理自己的私有智能体，对共享资源只有读取权限。后端每次读取和执行都复核授权，撤权后新访问会被拒绝，已交给外部服务的动作不能撤回。见[资源权限](../mechanisms/resource-permissions.md)。

外部应用用 API Key 调用，Key 绑定一个 Yuxi 用户，绑定 APP 时按终端用户的授权解析资源，见[API Key 接入](../advanced/api-key-integration.md)。

## 下一步

- [快速开始](./quick-start.md)：启动开发环境。
- [机制详解](../mechanisms/index.md)：输入队列、沙盒和知识库链路。
