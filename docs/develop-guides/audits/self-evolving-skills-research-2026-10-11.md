# 自进化 Skill 的反馈来源与 Yuxi 接入调研

## 阅读指引（2026-12-17 补充）

本节与文末“调研之后的进展”不属于 2026-10-11 的调研记录；从“调研记录（2026-10-11 原文）”起是当时的调研原文。

原文结论：先实现一条最小闭环——明确纠正或可验证的执行问题、一次复盘、修改专属 Skill 草稿、验证、提交完整包、后续执行使用。反馈说明希望改变什么，轨迹解释发生了什么，独立验证判断候选改动是否值得保留。

本调研只给建议，不修改业务、数据库和运行中的 Skill。证据分层：Yuxi 现状与外部方案机制为检查（Inspected）；适用性、闭环设计、触发时机与版本一致性为推断（Inferred）；学习收益、版本混用风险、Hermes 写入后的改进率未做实验（Not run）。

## 调研记录（2026-10-11 原文）

面向 Yuxi 维护者，回答四个问题：从什么证据学习、怎样把经验改成 Skill、怎样提交包含脚本的完整包、什么时候让新内容生效；阅读前需了解 Agent 专属 Skill、Project Workdir 与 Turn/Run。调研日期 2026-10-11，源码基线 `b642f0ab`；“自进化落在 Skill”指更新操作指南及其脚本、参考资料和模板，权重不变。

### 推荐的最小闭环（建议，Inferred）

明确纠正或可验证的执行问题 → 一次复盘 → 修改专属 Skill 草稿 → 验证 → 提交完整包 → 后续执行使用；三者结合可避免把普通运行记录直接当成正确经验。

第一阶段从用户主动要求“复盘并改进这个 Agent”开始，也可输入一次确定的失败及其修复；每次只处理一个有证据的问题，允许输出“不修改”。定时复盘、跨用户聚合、自出题训练和微调留到收益可测之后再做。文件修改沿用现有 read、write、edit、shell 能力，平台补齐受控入口：导出一致的编辑基准，验证后提交自身绑定包。

### 学习来源及其可信边界

- 用户明确纠正：保留原话和所指 Turn/Run，转成验收例；不能推出该偏好适用于所有用户。
- 用户评价与执行轨迹：评价只作挑选案例的信号，点赞不证明正确，沉默不代表成功；Run completed、退出码零或自述都不证明业务成功。
- 环境结果与自主探索：文件、数据库状态、测试断言、协议结果作成功判据；自己出题、自己判分不构成独立监督。

缺少外部判据的自我反思只生成候选假设，不能独自授权覆盖有效 Skill；临时故障修运行设施，私有偏好存用户作用域，业务事实进知识库，只有可复用操作方法进入专属 Skill。

经验条目最少保留原始 Input/Turn/Run、所用 Skill 内容哈希、纠正原文、期望结果和验证证据。共享 Agent 的变更沿用管理权限，普通使用者的反馈只是证据，写权限由服务端另行检查。

### 外部方案可借鉴的部分

- Hermes Agent 主产品：交付后复盘、手动复盘入口、文件包维护；未证明每次修改提高成功率。默认阈值为 10 个工具循环迭代或 10 个用户 turn，不能理解成每回合必改。
- ACE、GEPA、Voyager：小补丁合并、新旧对照筛选、脚本先执行后复用各有可借鉴之处，分别受反馈可靠性、evaluator 与搜索预算、实验环境限制。

标准 Agent Skills 已包含 `scripts/`、`references/`、`assets/`，把进化对象定义为完整文件包有现成依据；适用性为 Inferred，未在 Yuxi 上复现。来源：[ACE 原始论文](https://arxiv.org/abs/2510.04618)、[Agent Skills 规范](https://agentskills.io/specification)。

Hermes 已支持含 scripts 的 supporting files 增删改，并有单 Skill 锁、回滚、审批暂存与变更 ledger；缺口是默认后台 reviewer 可写脚本却无 terminal 执行权限，更新链路没有强制业务回归门禁。Yuxi 需提供候选验证、no-op 出口和与发布结果绑定的证据记录，不能把写入成功当成改进已验证；结论来自源码，未运行 Hermes 验证发生率。来源：[background_review.py](https://github.com/NousResearch/hermes-agent/blob/f86276d2ebcccf0530873c11e2965c3f1cbd5a31/agent/background_review.py)。其独立实验仓库当时只把第一阶段 SKILL.md 优化标为已实现，词重合评分不足以证明脚本业务效果。

2026-07-31 预印本《Rethinking Self-Evolving Agent Skills》：14 组设置中 388 个候选只有 55 个形成字节不同且验证更优的新最佳，11 个入选版本都来自含失败轨迹的条件，其中 9 个提高测试表现。它支持保留失败信息、验证筛选并允许不更新，但未证明 Yuxi 的收益。来源：[论文摘要与版本日期](https://arxiv.org/abs/2608.02636)。

### Yuxi 已有的基础与实际缺口（Inspected，未运行对应服务或测试）

- 绑定与提交：`Skill.bound_agent_id` 唯一外键，权限从 Agent 派生；`commit_skill_content` 先准备不可变目录再提交引用与哈希，`expected_revision` 拒绝过期覆盖，专属 Skill 可保存完整包历史并恢复。
- 编辑与工具：`/api/system/skills/{slug}/content` 已提供完整编辑基准和批量文本变更，缺目录提交的 Agent 适配层；`install_skill` 只安装到个人空间，没有自身绑定包的受控更新工具。
- 运行与投影：专属根在 Run 准备时预加载，manifest 记录内容哈希，但脚本字节未固定；沙盒 `/home/user/skills` 只读，开放共享挂载写权限会越过提交、授权和修订边界。
- 反馈与轨迹：点赞/点踩当时只有占位文本；Message/ToolCall、Turn/Run 与运行 manifest 已持久化，缺授权后的证据读取与关联入口。

随产品发布的 `source_type=builtin` Skill 禁止直接修改，自进化只针对 Agent 专属 Skill。背景见[内容提交决定](../decisions/implemented/2026-10-05-skill-content-commit.md)和[专属 Skill 决定](../decisions/implemented/2026-10-03-agent-bound-skill.md)。

### 怎样把轨迹转成 Skill 修改（Inferred）

复盘用一次独立受控执行，只读指定案例、当前包和验收条件，使学习与普通任务在计费和失败追踪上分开。

1. 选案例并定位原因：用户纠正，或有外部判据的失败与修复；只有指南遗漏和脚本缺陷直接改包，其余路由到相应 Owner。
2. 写假设并改草稿：记录触发条件、问题、待改文件、期待行为和不能回归的行为；`SKILL.md` 写适用范围和步骤，`scripts/` 放确定、重复且可测试的操作，一个问题一份小 diff。
3. 验证与决定：旧包复现目标问题、新包修复它，再用未参与改写的案例查回归；有实际收益才提交，否则保留旧包并记录被拒绝的候选。

例：分页接口漏掉第二页时，候选同时更新 `scripts/fetch_all.py` 的终止条件和 `SKILL.md` 的核对步骤，用固定多页响应检查全部 ID 与重复项。

判据、保留案例和授权规则由平台或管理者维护，待改进的 Skill 无权修改；写外部系统的脚本用受限测试环境和假数据，测试通过不赋予生产凭据或新增权限。

### 文件系统编辑与数据库提交怎样衔接（提议，名称不代表现有 API）

- `prepare_self_skill_edit()`：从受信任运行上下文定位当前 Agent，检查管理权限，持内容读锁把一致的完整包复制到当前 Workdir 的独立草稿目录，返回草稿位置和基准 revision。
- `submit_self_skill_edit(draft_id, evidence_refs)`：复核绑定、身份和草稿归属，冻结候选并校验哈希，验证后调用现有内容提交服务，返回验证失败、待审核、修订冲突或新 revision。

两个入口不接受任意 `agent_id`、Skill slug 或宿主路径，业务目标从实际 Run 派生；提交的必须是验证过的同一份字节，审核绑定候选哈希与基准 revision，审核后文件或正式版本变化即失效。提交继续用整包 `expected_revision`，并发只允许一个成功。权限沿用 Agent 管理范围，只具使用权限的用户、APP end_user 及其身份下的 Agent 不能借“修改自己的 Skill”获得管理权限。

### 触发时机与运行中的版本一致性

“记证据”“启动复盘”“发布内容”分三个时点：复盘不拖延原任务结果，也不把自身失败写成原任务失败。自动触发以业务 Turn 真实终态为准，经 `result_run_id` 找到最终结果；一次 Run 结束可能是 steer 让出或审批等待，不等于已有可评价结果。

当前最重要的限制（Inferred，未做并发实验）：Run 只固定已加载的根说明，脚本和参考文件仍从 uid 级实时投影读取；发布后即使没有新 Run 启动，已有 Run 的下一执行边界也可能读到新脚本，“只在 A 结束后发布”仍可能影响 B。

- 试点：手动触发加人工发布，在无相关活跃消费者的维护时段更新；这是操作约束，不是并发安全保证。
- 无人值守发布前：为专属完整包增加 Run 级固定读取，新 Run 用新引用，旧 Run 保留旧包至结束，运行引用须参与包与投影清理；审批恢复和 steer 会重新准备 Skill，要求整轮同一操作包时需升级为 Turn 级固定。

### 主要弱点与最小验收办法

- 错误归因：工具暂时不可用被学成永久禁用规则 → 固定输入复现，确认缺陷在指南或脚本，保留“不修改”。
- 自证循环与过拟合：Agent 改期望输出让测试通过 → 平台持有判据与保留案例，候选无权改判据；旧包与候选用相同模型和预算比较，含未参与改写的回归样例。
- 注入、副作用与版本混用 → 轨迹按不可信数据处理并保留来源；隔离执行、固定依赖；并发 Run 回读实际脚本产物及内容哈希。
- 误把写入当收益 → 记录目标问题修复、回归率、耗时、成本和回滚次数。

试点选一个重复且可验收的任务族，准备约 10–20 个覆盖常见输入与边界的案例（不代表统计有效性保证），改写案例与保留回归案例分开，固定模型、工具和预算，比较旧包、只复盘未发布的包、候选包；收益不清楚就保留原版。工程验收先复用[专属加载 worker E2E](https://github.com/xerrors/Yuxi/blob/main/backend/test/e2e/test_agent_bound_skill_e2e.py)，再补负向案例：普通使用者提交、指定其他 Agent、草稿越界、过期 revision、验证后改字节、旧运行所用包被清理。交付顺序：手动案例验证改进 → 编辑/提交入口与证据关联 → 完整包运行固定与脚本验证 → 受控自动发布 → 按真实收益决定定时复盘、GEPA 候选搜索或自主探索。

### 本次验证范围（2026-10-11 实际执行，本次整理未重跑）

- `python3 scripts/verify_engineering_contracts.py` 与 `python3 -m unittest scripts.test_verify_engineering_contracts`（64 项）：Passed。
- `cd docs && pnpm run build`：Passed，有体积提示，无构建错误；相对链接、尾随空白、末尾换行与 `git diff --check`：Passed。
- 后端 unit、真实 HTTP integration、worker E2E、Hermes 运行和论文实验：Not run。

本记录未读取部署凭据、真实会话或用户工作文件。正式实现需先建立 proposed decision，并按[测试规范](../testing-guidelines.md)完成验证。

## 调研之后的进展（2026-12-17 补充）

第一阶段采集已由[用户反馈与 Agent 改进标记采集](../decisions/implemented/2026-10-11-agent-feedback-collection.md)落实：网页接口只接收用户评价并拒绝 API Key，运行时工具 `mark_for_improvement(reason)` 接收智能体标记。原文描述的点赞/点踩占位状态已被该决定取代；自动反思、候选验证、Skill 更新与发布一致性仍未实现，该决定把它们留给独立契约。

原文的 Yuxi 源码链接指向 `blob/main`，不是调研基线 `b642f0ab`。按当前工作区核对（含未提交改动，未单独比对 HEAD `9eb99ad5`）：skills 与 agents 模块文件、skills 路由、`RefsComponent.vue` 和 E2E 测试存在；`backend/test/integration/api/test_agent_bound_skill_versions.py`、`backend/yuxi/modules/extensions/tools/builtin/install_skill.py`、`docker/sandbox_provisioner/app.py` 不存在，同目录现存 `test_agent_bound_skill.py`。Hermes 的固定提交、论文版本与外部链接按当时记录保留，本次未重新核对。
