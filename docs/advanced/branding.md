# 自定义品牌信息

品牌信息分两个配置面：站点信息由后端从 YAML 读取，主题色和图标改前端 CSS 变量。

## 站点信息写在哪里

后端只读一个 YAML，来源不合并：设置 `YUXI_BRAND_FILE_PATH` 就只读这个路径，否则读 `info.local.yaml`，文件不存在时回退 `info.template.yaml`。`info.local.yaml` 被 `.gitignore` 忽略，没有就复制同目录的 `info.template.yaml`。

```yaml
branding:
  name: "Example App"
  logo: "/logo.svg"
  title: "让团队知识更容易被使用"
  login_bg: ""
footer:
  copyright: "© Example App"
  user_agreement_url: "/protocols/user-agreement.template.html"
  privacy_policy_url: "/protocols/privacy-policy.template.html"
```

前端只读这七个键，其他键不生效；`{{YUXI_VERSION}}` 读取时替换成当前版本。图片和协议页面放在 `frontend/public` 下，路径从站点根写起。

留空时：首页名称为空，登录页和侧栏显示 `Yuxi`；登录页不显示 Logo；首页不显示标题；页脚显示 `All rights reserved`。首页主标题按第一个全角逗号分成两行。`login_bg` 留空或填 `/login-bg.jpg` 且加载失败时用内置长城插画，其他地址加载失败会显示加载失败的图片。

协议链接都有值时，登录页和初始化页显示勾选项；用户没勾选，密码登录、OIDC 登录和创建管理员都会被拒绝；任一为空就不显示。模板在 `frontend/public/protocols/`，上线前让法务审核。

`YUXI_BRAND_FILE_PATH` 写 API 进程能看到的路径，相对路径按工作目录解析；开发 Compose 和生产镜像的工作目录都是 `/app`，`backend/yuxi` 对应 `/app/yuxi`。

## 让改动生效

API 每次处理 `/api/system/info` 都重新读文件，不用重启；前端一个页面会话只请求一次，要刷新整页才重新读取。开发环境改完刷新即可。

生产环境的 YAML 复制进 API 镜像，改完要重新构建并重建 api；改 `YUXI_BRAND_FILE_PATH` 同样要重建，`docker compose restart` 不更新容器环境：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build --force-recreate api
```

Logo、协议页面和登录背景图由 Web 镜像提供，改完用同样的 Compose 参数执行 `up -d --build frontend`。

## 核对结果

`GET /api/system/info` 无需认证，返回 YAML 解析结果；端口由 `YUXI_API_PORT` 决定，开发 5050，生产 6050 且只监听本机：`curl http://localhost:5050/api/system/info`。确认后刷新页面，核对首页和登录页的名称、Logo、标题、页脚与协议勾选项；登录页页脚版权由产品名称和当前年份生成，不读 `footer.copyright`。

解析失败时接口返回空配置，页面退回 `Yuxi` 和 `All rights reserved`，协议勾选项消失；API 日志里有 `Failed to load info config`。

## 主题样式

主题色改 `frontend/src/assets/css/base.css`（浅色）和 `base.dark.css`（暗色）里的 `--main-color` 与 `--main-*` 色阶，`frontend/src/shared/model/theme.js` 运行时读 `--main-color`，不用改；换色后检查各状态的对比度。生产环境重新构建 Web 镜像，命令见[让改动生效](#让改动生效)。
