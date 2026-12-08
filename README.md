# t2i 图像工作室

单账号文字生成图片系统，包含独立的 Vue 3 前端、Go API、Redis Streams 和 Python CPU 推理 Worker。前端通过 Nginx 同源代理调用 API，拥有独立镜像、Deployment 和 Service；API 和 Redis 采用单副本部署，独立的 Profile 服务提供 CPU 时间线分析。

登录后可提交 3–500 字描述，在两个执行组间轮询分配任务，生成一张 256×256 PNG。页面支持会话恢复、进度、任务详情、下载、历史记录和单项/批量删除，默认保留七天。

取得完整源码后，在仓库根目录开始：

```sh
make init
# 填写 deploy/config.local.json；需要指定明文凭据时填写 deploy/secrets.local.json
make setup
make render
make build
make publish
make prepare
make deploy
make verify
```

登录地址取自 `cluster.public_origin`。日常更新配置执行 `make deploy`，启停与原规模重启分别执行 `make stop`、`make start`、`make restart`。浏览器、Profile 与 RUM 验收使用 `make verify MODE=browser|profile|rum`。运行 `make help` 查看开发、维护和专项测试入口。

## 项目文档

| 文档 | 适用场景 |
| --- | --- |
| [系统架构与任务接口](docs/system-architecture-and-task-api.md) | 了解任务从提交到回收的过程，查阅 HTTP 接口、队列和重试语义 |
| [部署配置与运维](docs/deployment-configuration-and-operations.md) | 首次部署、配置凭据与遥测、启停服务、管理运行记录和迁移旧队列 |
| [项目开发与测试](docs/development-and-testing.md) | 修改与同步源码、维护依赖和部署模板、选择测试入口、验收发布版本 |
| [推理服务可观测性设计与实现](docs/inference-service-observability.md) | 从浏览器操作追踪到推理步骤，核对创作漏斗，从观测云链路定位 CPU 算子 |
| [从图像生成到 CPU 算子分析](docs/inference-observability-in-action.md) | 通过一次图像生成的实际截图查看 RUM 事件、Worker 链路和 CPU 算子耗时 |

## 许可证

Copyright 2026 baihongru.

本项目原创代码采用 [Apache License 2.0](LICENSE) 许可。第三方依赖和模型权重分别遵循其各自的许可证。
