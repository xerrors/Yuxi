# 参与贡献

感谢你关注 Yuxi。欢迎提交 Issue、修复 Bug、补充测试、改进文档或贡献新功能。

## 开始前

- 先搜索 [Issues](https://github.com/xerrors/Yuxi/issues)，避免重复工作。
- 较大的功能、公开接口、权限或架构变化，先在 Issue 或 [Discussions](https://github.com/xerrors/Yuxi/discussions) 讨论范围和方案。
- 一个 PR 只解决一个明确问题，不混入无关重构、格式化或顺手优化。
- 跨模块改动查阅 [ARCHITECTURE.md](../ARCHITECTURE.md) 的相关章节。

完整的 Fork、开发、测试、Review 和 PR 说明见[开发贡献指南](../docs/develop-guides/contributing.md)。文档改动请同时阅读[文档编写与维护规范](../docs/develop-guides/documentation-guidelines.md)。

## 开发环境

先按[快速开始](../docs/intro/quick-start.md)初始化本地 Container 沙盒环境，再用 Docker Compose 启动开发环境：

```bash
docker compose --profile container up --build -d
docker compose ps
docker compose logs --tail=100 api
```

前端保留 Vite 热更新。API 与 worker 挂载源码，修改后执行 `docker compose restart api worker` 生效；环境变量变化需要重新创建容器。共享定义与数据库初始化按[开发贡献指南](../docs/develop-guides/contributing.md#_2-开发环境)处理，完整服务拓扑以 `docker-compose.yml` 为准。

## 常用检查

按[本地验证与 CI](../docs/develop-guides/testing-guidelines.md#本地验证与-ci)选取本次改动所需的检查。PR 列出实际结果和未执行项。

## Pull Request

使用[统一模板](PULL_REQUEST_TEMPLATE.md)。简介必填。让没读过 Issue 和代码的人也能看懂谁遇到了什么问题、造成什么影响、这次怎样解决，以及合并后有什么变化。[贡献指南](../docs/develop-guides/contributing.md#_6-commit-和-pull-request)提供了示例。正文补充影响范围和验证结果。界面变更说明真实页面的验证结果，关键视觉差异可附截图或录屏；接口、配置或行为变化同步更新文档。重大取舍附决策记录；高风险改动说明独立验证、反例和未验证范围。

提交信息使用中文 Conventional Commit，例如：

```bash
git switch -c docs/improve-guides
git add <changed-files>
git commit -m "docs: 完善项目文档"
git push -u origin docs/improve-guides
```

## 问题反馈

- Bug 和功能建议：[GitHub Issues](https://github.com/xerrors/Yuxi/issues)
- 方案讨论：[GitHub Discussions](https://github.com/xerrors/Yuxi/discussions)
