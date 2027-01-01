# 开发和生产构建共用同一份依赖与源码。
FROM node:22-alpine AS frontend-source
WORKDIR /app

# pnpm 版本与 package.json 的 packageManager 字段保持一致。
RUN npm install -g pnpm@11.24.0

COPY --chown=0:0 --chmod=0644 ./frontend/package*.json ./
COPY --chown=0:0 --chmod=0644 ./frontend/pnpm-lock.yaml* ./
COPY --chown=0:0 --chmod=0644 ./frontend/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile --registry=https://registry.npmmirror.com

COPY --chown=0:0 ./frontend .
# 仅规范化项目文件，保留包管理器安装的可执行依赖。
RUN find /app -path /app/node_modules -prune -o -type d -exec chmod 0755 {} + \
    && find /app -path /app/node_modules -prune -o -type f -exec chmod 0644 {} +

# Compose 启动开发服务器。
FROM frontend-source AS development
ENV TZ=Asia/Shanghai
EXPOSE 5173

FROM frontend-source AS build-stage
RUN pnpm run build

# 生产环境运行阶段
FROM nginx:alpine AS production
COPY --from=build-stage --chown=0:0 /app/dist /usr/share/nginx/html
RUN find /usr/share/nginx/html -type d -exec chmod 755 {} \; \
    && find /usr/share/nginx/html -type f -exec chmod 644 {} \;
COPY --chown=0:0 --chmod=0644 ./docker/nginx/nginx.conf /etc/nginx/nginx.conf
COPY --chown=0:0 --chmod=0644 ./docker/nginx/default.conf /etc/nginx/conf.d/default.conf
EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
