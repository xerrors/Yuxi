# 管理 Skills

Skill 是一个可复用的操作说明包，通常包含一个 `SKILL.md`、提示词、参考资料和可选脚本。智能体先看到 Skill 的描述，再按需要读取 `SKILL.md`。读取说明不会注册工具或授予 MCP 能力；需要配套运行能力时，由部署插件组合并按需加载。

## 什么时候用 Skill

稳定、可复用的工作方式放进 Skill，例如文档处理、研究流程或某个外部服务的操作规范；单次任务要求直接写在对话里。

## Skill 保存在哪里

| 来源 | 位置和事实 | 谁可以安装/管理 |
| --- | --- | --- |
| 内置 | 随代码发布，由 `app-init` 同步文件和元数据 | superadmin 可以启用/停用，不能删除或直接编辑 |
| 共享（上传/远程） | 不可变 Skill 内容包 + PostgreSQL 当前引用和索引 | 管理员按共享范围管理 |
| Agent 专属 | Skill 持久目录 + 唯一 Agent 绑定 | 访问与管理权限跟随所属 Agent |
| 个人 | 当前用户 UserWorkspace 的 `agents/skills/<slug>` | 当前用户；不创建共享 Skill 数据库记录 |

- 共享和内置 Skill：`/home/user/skills/<slug>/`，对 Agent 只读；
- 个人 Skill：`/home/user/workspace/agents/skills/<slug>/`，位于当前用户的 UserWorkspace。

沙盒标准目录 `~/.agents/skills` 链接到 `/home/user/workspace/agents/skills`，CLI 全局安装与网页个人安装使用同一份持久文件。

### 同名 Skill 怎么算

- 普通 Skill：同一用户有个人 Skill 和共享 Skill 使用同一个 slug 时，个人版本覆盖该用户看到的共享版本。删除个人版本后，共享版本仍可访问时在下次运行恢复。
- 插件入口和配套 Skill：不能被个人同名内容替换。个人 Skill 与插件入口同名时，`load_plugin` 返回「插件入口不可访问，不能加载。」；与配套 Skill 同名时返回「`插件配套 Skill 不可用：<slug>`」，该次运行按能力受限处理。解决办法是重命名或删除个人 Skill。
- Agent 专属 Skill：与个人 Skill 同名时，运行准备直接失败，错误是「个人 Skill 与智能体专属 Skill 标识冲突，请重命名个人 Skill」。

## 创建 Skill

目录至少包含根级 `SKILL.md`，可选 `tools/` 脚本和 `prompts/` 提示词或参考资料。`SKILL.md` 用 YAML frontmatter 声明元数据，正文写清「何时使用」和「操作步骤」。

必填字段是 `name` 和 `description`，名称和显式 `slug` 最多 128 个字符。`slug` 可省略：符合机器标识格式的 `name` 直接作为 slug；中文展示名转为拼音，英文大写转小写，空格和其他分隔符转为短横线，派生结果最多 64 个字符；没有可用字母或数字时使用 `skill-` 加名称 SHA-1 的前 12 位。展示名保留原样。显式 `slug` 必须是小写字母、数字和单个短横线，其他写法会被拒绝。

Skill 不接受 `tool_dependencies`、`mcp_dependencies`、`skill_dependencies` 运行依赖字段。脚本可以说明所需软件或账号，但这些说明不会自动安装软件、建立 MCP 连接或扩大权限。需要完整运行能力时，由开发者在部署插件中声明，见[部署插件决定](../develop-guides/decisions/implemented/2026-11-17-agent-plugins.md)。

## 安装方式

进入“扩展 → Skills”，可以选择：

1. **推荐 Skill**：前端预置的远程合集，加载后同样经过远程拉取和草稿确认。
2. **上传**：上传 ZIP 或单个 `SKILL.md`，解析后生成草稿。
3. **远程安装**：从 GitHub 仓库、ModelScope Skill 或合集拉取一个或多个 Skill。
4. **在线编辑**：编辑已有且有管理权限的共享 Skill 文件。
5. **Agent 内安装**：通过 `execute` 执行 `npx -y skills add <source> -g -y`，全局安装直接进入当前用户的个人目录。联网来源需要沙盒允许网络访问。

### 草稿与确认

上传和远程安装都先解析为草稿，再选择安装位置并确认。

- 草稿里的可安装条目只有已解析的临时包，远程拉取或解析失败的条目单独显示且不能确认安装；确认前可以检查名称、说明和文件。草稿一小时后过期，过期后确认报「安装草稿已过期」；取消草稿不会写入正式 Skill，只有创建它的账号或管理员能确认和删除。安装位置默认是个人 Skill，只有管理员能改选共享 Skill；个人安装只写当前用户的工作区、不写数据库，共享安装需要管理员角色并写入 PostgreSQL 索引。共享范围在确认前设定：管理页在管理员可选全局时默认全局共享，可改为部门或指定人；通过接口确认且不传 `share_config` 时，范围是仅操作者本人。上传包不超过 10 MiB，ZIP 必须且只能包含一个 `SKILL.md`，展开后不超过 50 MiB、2000 个条目；远程拉取在接收边界限制 1000 个文件、100 MiB、2000 个条目和 64 层目录，超限的远程包只能装到个人目录。个人安装遇到同名目录就失败，即使目录为空；共享安装遇到已占用的 slug 时自动追加 `-v2`、`-v3` 并同步改写包内 frontmatter，不覆盖已有共享 Skill；安装结果逐项返回成功或失败，失败项留在草稿里等待重试。

### 在线编辑

有管理权限的用户可在 Skill 详情页编辑文本文件；切换文件或页签会保留草稿，文件区域的“保存修改”一次提交全部内容，根文件的名称和描述同步到数据库索引。保存时提交加载完整内容时取得的修订值，其他人修改任何文件后页面拒绝覆盖并保留全部草稿，需要核对最新内容后重试；离开页面或刷新时未保存的修改会触发确认。共享范围和启停状态分别保存。只有文本扩展名的文件能在线编辑或读取，根级 `SKILL.md` 不能删除，也不能改成目录；每次提交都会重新校验 50 MiB、2000 个条目的内容上限。

内置 Skill 不能在线编辑或删除，superadmin 只能启用或停用。个人 Skill 没有在线编辑入口，只能读取文本文件和删除。改内容有两条路：在沙盒里用 CLI 和文件工具直接改个人目录；或重新安装。重新安装前必须先删除同名个人 Skill，否则确认安装报「`个人 Skill 源已存在同名 Skill: <slug>`」，目录为空也失败。删除会移除整个目录，没有历史版本，个人 Skill 也没有导出 ZIP 的入口；需要留底时，先在沙盒里把目录复制到 Workdir 或 User Data。

### Agent 专属操作指南

在已有智能体的编辑弹层选择“专属 Skill”，可以创建最小操作指南，或上传单 Skill ZIP；上传限 10 MiB，展开后限 50 MiB、2000 个条目。ZIP 仅用于首次导入，已有专属 Skill 时通过编辑入口修改文件，上传接口返回 409 且保留原内容。新建智能体时可以直接附带 ZIP，创建完成后在“专属 Skill”回读指南和资源；高级配置中也可选择或独立创建共享 Skill，提交与失败行为见 [创建智能体](./agents-config.md#创建智能体)。

专属入口直接预览只读 `SKILL.md`，“编辑”打开共用文件详情页。专属 Skill 自动预加载，只提供操作说明，工具和 MCP 能力由智能体配置或插件提供；访问与管理权限跟随智能体，普通 Skill 列表和选择器隐藏该绑定，不单独配置共享范围、停用或删除，资产随智能体删除。内置智能体同样支持专属 Skill，其绑定持续保留。

预加载根文本在本次 Run 内保留准备时内容；后续 Run 使用新内容。脚本和参考文件通过实时用户投影读取。同一用户的多个 Agent 共用用户投影，因此专属绑定用于配置与预加载，不提供同用户不同 Agent 之间的文件保密边界。APP 终端用户的绑定读取跟随其 Agent 的显式可见性，其他 Skill 内容仍按实际终端用户权限解析。详情见[工程决策](../develop-guides/decisions/implemented/2026-10-03-agent-bound-skill.md)。

### 专属 Skill 的历史版本

专属 Skill 使用固定的短 slug（新绑定为 `self-UUID8`），保存直接更新当前内容。在历史页点击“发版”为当前已保存内容生成完整快照，有未保存草稿时先保存或放弃，不会自动保存；版本名由北京时间年月日与 UUID8 组成，例如 `20261004-a1b2c3d4`。“恢复”并确认会覆盖当前内容的全部文件，尚未发版的修改会丢失，需要保留时先发版；恢复前同样要先保存或放弃未保存草稿。恢复不会创建新版本，也不改变 Agent 绑定。历史包只读，可单独删除，删除快照不改变当前内容；删除 Agent 会清理当前包与全部历史。普通 Skill 不提供历史版本入口。

恢复会校验当前整包修订、历史文件完整性和元数据。历史包仍带 `tool_dependencies`、`mcp_dependencies` 或 `skill_dependencies` 时，恢复直接失败；历史包只读，只能把内容复制到当前内容、删掉这些字段后重新发版。修订冲突时刷新后核对内容再恢复。运行中的根说明与辅助文件仍遵循[现有运行加载机制](../mechanisms/agent-runtime.md)。

### 远程来源限制

超级管理员在“设置 → 安全设置 → Skill 配置 → 远程来源白名单”中维护 `remote_skill_source_policy.allowed_hosts`，默认允许 `github.com` 和 `modelscope.cn`；主机名必须精确匹配，保存空列表会关闭管理页远程安装。此设置不约束用户在沙盒中自行执行 CLI 的网络访问。来源必须是无凭据的 HTTPS 地址，端口为 443，不带查询参数和片段；`owner/repo` 简写会转换成 `https://github.com/owner/repo`，要求 `github.com` 在白名单内。

“全局搜索发现”按关键词检索 `skills.sh` 的开源 Skills，批量拉取安装。

搜索词不能以短横线开头，最长 4096 字符。

拉取经来源白名单，安装前确认草稿；白名单不是出口防火墙。

宿主拒收绝对路径、路径穿越和符号链接，并限制文件数、目录深度和总大小。

安装前审查来源、提示词和脚本权限；数据库密码、云平台密钥和 Cube 控制凭据不进 Skill 或 Agent 环境。

## 正文加载时机

Agent 的 `skills` 配置语义（`"all"`、固定数组与默认值）由[资源选择契约](./agents-config.md#资源选择语义)拥有。每个 Run 按当前用户权限解析普通共享选择，并合并个人 Skill；`skills=[]` 时个人 Skill 仍可发现，插件专属入口除外。个人安装不修改 Agent 配置，后续 Run 自动发现新增内容。插件引用的配套 Skill 进入当前授权的内容范围，但不会变成用户直接选择。

### 普通渐进读取

模型先得到普通 Skill 的名称、描述和 `SKILL.md` 路径，需要时通过文件工具读取正文；工具结果进入对话，不保存“Skill 已激活”状态，也不因读取文件开放工具，上下文压缩后可以再次读取说明。插件入口不进入普通 Skill 目录，模型调用 `load_plugin` 才收到入口正文，同时由平台保存插件激活状态；即使通过文件工具读取了入口文件，也不能绕过插件加载开放工具。插件的状态与授权边界见[Agent 运行时](../mechanisms/agent-runtime.md)。

### 预加载

`preload_skills` 指定需要从首轮提供完整说明的普通 Skill，可预加载的只限当前已选且可访问的共享和内置 Skill，插件入口不能预加载；预加载只影响说明，不开放工具或 MCP。预加载根文件缺失或不可读时，Graph 创建明确失败。通用配置默认不预加载，内置角色可在预设中指定普通 Skill，预设仅初始化新记录，不覆盖已有配置；选择全部时读取当前所选的普通共享 Skill 正文，同名个人版本覆盖时读取个人内容，其余个人 Skill 按需读取。固定列表和全部模式遵循[资源选择契约](./agents-config.md#资源选择语义)。

## 权限和选择

共享 Skill 使用 `source_type`、`share_config` 和 `enabled` 表达来源、范围和启用状态。范围使用 version 2 的 `read_scope`、`manage_scope`，可以是全局、部门或指定用户。范围关系遵循[资源权限的同类型子集规则](../mechanisms/resource-permissions.md#共享资源)。

- `superadmin`：可见并使用全部允许的共享和内置 Skill，可管理全部共享 Skill 并维护内置 Skill。- `admin`：可见并使用命中读取范围且已启用的 Skill，可管理自己的或同时命中读取和管理范围的非内置 Skill。- 普通用户：可见并使用命中读取范围且已启用的 Skill，只能管理自己的个人 Skill，共享 Skill 只读。

停用的共享 Skill 不再能被使用，管理者仍能在管理页看到并重新启用。普通用户安装的新 Skill 固定进入个人来源，不配置共享范围；管理员安装到共享来源时才写入 PostgreSQL 索引，并可以配置部门或用户范围。Agent 配置选项只展示可访问的普通共享和内置 Skill，不展示插件入口；后端在保存时校验共享引用，运行时按当前用户身份加载个人目录。

Agent 配置中的 Skill 选择不能扩大用户的文件、知识库或 MCP 权限。

## 验证改动是否生效

Skill 内容和授权每次运行按当前用户重新解析，下一次 Run 生效；个人安装不改 Agent 配置，所以不用改选择。Agent 配置里的 Skill 选择和预加载在新建会话时写入快照，已有会话沿用创建时的快照，时点见[配置何时生效](./agents-config.md#配置何时生效-怎样验证)。可以这样核对：

可以这样核对：

- 管理页“扩展 → Skills”按推荐、个人技能、内置、共享分组，个人卡片和被它覆盖的共享卡片同时出现；Agent 配置的 Skill 选择器只列共享和内置 Skill，个人 Skill 运行时自动合并。- 运行时模型先看到名称、描述和 `SKILL.md` 的绝对路径，预加载的 Skill 直接带正文；预加载根文件缺失或不可读时运行准备失败，错误信息带 Skill 名称。- 个人目录里目录名与 `SKILL.md` 的 slug 不一致、含符号链接或无法解析的目录会被跳过，管理页和运行时都看不到，跳过原因只写进服务日志，见[查看日志](../advanced/deployment.md#查看日志)。- 用一个真实 Agent Run 核对模型读取的正文和最终产物。

## 撤回和回退

- 个人 Skill：管理页或沙盒删除目录，没有历史版本，同名共享 Skill 在下次运行恢复。- 共享 Skill 内容：只能在线编辑改回，没有历史版本。- 共享范围：改小后先撤下已有投影再按新授权重建，失败时保留撤销结果，由下一次运行准备补偿。- 共享 Skill 启停：停用后各用户投影在提交前撤下；运行中的 Run 从下一次模型请求起不再看到该 Skill，已读入对话的正文不撤回。- 共享 Skill 整体：删除批量最多 50 个且逐项独立提交，Agent 配置里保留的 slug 在运行时按当前可用范围过滤；删除前可在详情页导出 ZIP 留底，导出需要管理权限。- 专属 Skill：恢复历史版本覆盖当前全部文件，未发版的修改丢失；删除历史快照不改变当前内容。- 内置 Skill 只能停用；安装草稿取消或过期后不写入正式 Skill。

## 对话组件 Skill

内置 `chat-widgets` 用于图片、指标卡、状态列表、对比表、数据图表和简短表单；内置“智能助手”预设预加载它，从首轮获得完整说明，其他 Chatbot 通过 Skill 描述发现并按需读取正文。用户无需指定 Skill 或编写 JSON。组件 Skill 遵循已选且可访问的资源范围，组件字段和完整 JSON 示例由 [SKILL.md](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/skills/builtin/chat-widgets/SKILL.md) 维护。

在智能体配置中确认 Skills 选择包含 `chat-widgets`；使用默认“全部”的 Agent 会在下一次运行发现它，固定允许列表需要显式选入。启用联网查询工具后可在正式会话直接描述需求，模型遵循 Skill 说明查询数据并输出图表，每张图带日期范围、单位和来源；工具触发审批时按会话中的现有审批界面处理，数据查询失败时回复说明缺失，不生成假天气。最终回复中的图表随历史消息保存，刷新会话后继续渲染。

Agent 把组件放在完整闭合的 `widget` JSON 围栏中，聊天前端按有限组件子集渲染。Form 支持文本输入、多行文本、单选和日期，提交时先做必填和日期范围校验，通过后把填写结果作为普通用户消息发送，模型收到后继续回答；Button 只支持发送消息，不直接调用业务接口，编辑器里的未发送草稿、图片和附件不随表单提交。

## 运行时文件行为

共享和内置 Skill 投影对 Agent 只读，但沙盒命令仍可能执行其中的脚本；脚本如需写文件，应写入当前 Project Workdir 或 User Data，不要写入 Skill 目录。个人 Skill 直接从当前用户工作区读取，不会复制到共享投影。Skill 的选择只影响说明目录和预加载，共享投影按用户授权集合生成，不会因为某个 Agent 选择了 Skill 就改变 Sandbox 身份；路径穿越、沿符号链接访问和跨用户访问由文件系统边界拒绝。

## 从运行依赖升级

离线迁移的起点是正式 `v0.8.0` 的 business 2 / knowledge 2。按[部署指南](../advanced/deployment.md#_3-数据库与文件目录)排空任务、停写并成套备份。迁移使用目标版本的 API 镜像，保留原数据库、原工作区和 Skill 挂载。

### 导出与审阅

标准 0.8.0 随发行清单同步了知识库与 DeepWiki。知识库专用的 `delegation` 和系统同步身份可从旧行确认。DeepWiki 的 headers 也可用于普通连接，因此先从旧部署清单核实 `deepwiki-official` 的来源，再运行：

```bash
install -d -m 700 ./migration
docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps \
  -v "$PWD/migration:/migration" api uv run --no-sync --no-dev python -m yuxi.migrations.agent_plugins \
  export /migration/agent-plugins --legacy-builtin deepwiki-official
```

`./migration` 须允许容器用户写入（生产默认 UID 1000）。`plan.json` 包含旧配置、行 ID 和受影响的会话，请限制目录读取权限。旧库没有 DeepWiki 时省略该参数。自定义清单中的其他内置连接，包括新版撤下的连接，逐项核实后追加 `--legacy-builtin <slug>`。同名普通连接须先解决标识冲突。

- 旧知识库连接或已选的旧知识库 Skill 转换后可启用 `knowledge-base`，`mcps: "all"` 保留对普通连接的动态选择，连接行、管理员启停状态和工具策略保留。- 自定义 Skill 的运行依赖随部署插件交付：核对导出的 `deployed/*.json`，把声明放入目标仓库的 `backend/yuxi/modules/extensions/plugins/deployed/`（目录缺失时创建），重建目标 API 镜像供迁移和服务共同使用；只有通用工具依赖的 Skill，以及内置 `image-gen`、`deep-research`，保留为普通 Skill。- 0.8.1 丢弃「激活或预加载共享 Skill 额外授予其声明的通用工具」这项隐式授权，保留 Agent 和会话原有的 `tools` 选择；仍需使用的工具要在 Agent 配置中显式选择并新建会话验证，已有会话继续使用其冻结的工具选择。- 新插件含额外连接、配套 Skill、工具或调用钩子时，迁移会报告冲突；先在旧配置中移除该连接，升级后再按需启用整包。- 随代码分发的 Skill 与旧库上传包或远程包同名时，导出和应用都会报告冲突；先备份已安装包和授权，用另一标识重新安装、更新引用并核对内容和访问权限，再移除冲突标识重新导出。- 个人 Skill 的旧依赖字段从未授予权限，预检会指出需要审阅并删除这些字段的文件。

### 应用与回读

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps \
  -v "$PWD/migration:/migration" api uv run --no-sync --no-dev python -m yuxi.migrations.agent_plugins \
  apply /migration/agent-plugins
```

应用命令先在锁内复核源数据、Skill 内容、部署声明和审阅计划，再转换受影响的 Skill、智能体和会话配置，完成目标版本需要的业务表结构升级，并在同一数据库事务中登记 business 3。历史 Input、Run manifest、Skill 历史版本和个人 MCP 凭证都保留，会话协作插件沿用原有选择。

应用完成后回读域版本，应为 business 3 / knowledge 2。该版本可以重复执行 `apply`。按[迁移后恢复服务](../advanced/deployment.md#迁移后恢复服务)启动目标版本，用原账号核对会话、知识访问、所选插件和 MCP 开关。若需回退，恢复维护前的成套备份和旧代码。
