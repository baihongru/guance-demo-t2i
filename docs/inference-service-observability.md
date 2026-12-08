# 推理服务可观测性设计与实现

API 接受提交、Worker 持久化终态、浏览器观察到结果，是一次生成中的三个时刻。分析提交后的耗时，需要沿消息追到推理进程；分析用户转化，需要知道浏览器实际看到了什么；分析某轮推理内部的 CPU 开销，则需要该轮的算子时间线。

| 要回答的问题 | 观测数据 | 关联方式 |
| --- | --- | --- |
| 用户在哪一步停止创作？ | 观测云 RUM 的 View、Resource、Action、Error 和按采样启用的会话重放 | 用 `flow_id` 识别一次登录流程，用 `attempt_id` 识别一次创作，API 受理后绑定 `task_id` |
| 一次生成慢在请求、模型加载、推理还是图片上传？ | Go API、Python Worker 的 OTel Trace | HTTP 请求头、Redis 消息和进程启动参数传递 W3C Trace Context |
| 同一执行组的耗时分布、失败数和资源使用如何变化？ | OTLP 指标及 stdout 结构化日志 | 按服务、版本、执行组和进程角色聚合，有活动上下文的日志携带 `trace_id`、`span_id` |
| 某个推理 Span 内执行了哪些 CPU 算子？ | 按任务采集的 PyTorch Chrome Trace 文件，由独立服务提供 Perfetto | 用任务 ID 取文件，用 Trace ID 和 Span ID 核对执行和采集边界 |

浏览器接入的是观测云 RUM SDK。服务端使用 OTel API、SDK 和 OTLP 导出 Trace、指标。CPU Profile 是 PyTorch 生成的文件，采用项目定义的元数据与 OTel Span 关联。这三条数据路径有独立的开关、传输方式和验收依据。

[前端 RUM 与业务埋点](#前端-rum-与业务埋点) · [Go API 的 SDK 装配与请求边界](#go-api-的-sdk-装配与请求边界) · [Worker 链路与推理插桩](#worker-链路与推理插桩) · [Worker CPU Profile 与观测云联动](#worker-cpu-profile-与观测云联动) · [观测数据验收](#观测数据验收) · [创作转化漏斗](#创作转化漏斗)

## 前端 RUM 与业务埋点

### 设计原则与依据

首屏渲染、恢复登录和提交任务都可以在 RUM 就绪前发生。把 SDK 放在页面挂载的等待链上，会让配置服务器或采集网关的一次故障影响所有用户。页面应能独立启动；允许最早的请求缺少浏览器 Span，并限制初始化期间暂存事件的数量和时间。

用 SDK 自动记录页面访问、资源耗时和组件错误，用业务动作回答用户走到了哪一步。一次点击可能未通过校验，HTTP 202 只能说明任务已受理，服务端生成成功也不能证明用户已看到结果。自定义动作应在能确认相应事实的代码处触发。Action 和回放由观测云 SDK 定义；与后端 OTel 对接的是发往 API 的 HTTP 请求上下文。[观测云自定义 Action](https://docs.guance.com/real-user-monitoring/web/custom-sdk/add-action/) · [OTel 上下文传播](https://opentelemetry.io/docs/concepts/context-propagation/)

### 代码实现

1. **加载与隔离。** Vue 创建一个 RUM 适配器并通过 `provide` 注入。入口调用 `void rum.start(app)` 后立即挂载页面。`start` 复用首次调用的 Promise，从 `/rum-config.json` 读取公开配置，仅在启用时动态导入锁定版本的 SDK 和 Vue 插件。配置请求和模块加载各有 5 秒超时，启动期间最多暂存 32 条动作，5 秒后过期。初始化失败清除暂存动作，SDK 异常由适配器处理。首个 `/api/me` 可能早于插桩生效。[Vue 入口](../frontend/src/main.js#L6) · [适配器](../frontend/src/rum.js#L6) · [SDK 导入](../frontend/src/rumSdk.js) · [依赖锁](../frontend/package-lock.json) · [公开配置](../scripts/ops/config.py#L282)
2. **身份与传播。** 显式登录成功后用服务端确认的用户名设置 RUM 的 `user.id` 并切换 Session；刷新恢复登录沿用 Session，退出或会话失效时清除身份。切换身份时丢弃旧身份的待发动作。`allowedTracingUrls` 仅匹配同源且路径以 `/api/` 开头的请求。配置 `traceType=w3c_traceparent` 后，Go HTTP 插桩可接续浏览器请求上下文。[初始化与传播范围](../frontend/src/rum.js#L50) · [会话与任务操作](../frontend/src/useStudio.js) · [观测云用户标识](https://docs.guance.com/real-user-monitoring/web/custom-sdk/user-id/)
3. **自动采集与隐私。** SDK 记录 View 和 Resource，Vue 插件捕获组件错误。交互 Action 和会话重放分别受配置控制。回放使用 `defaultPrivacyLevel=mask`，账户输入、提示词、图片、错误与历史作品区域额外标记 `data-gc-privacy=hidden`。启用 `enablePrivacyForActionName`，按钮使用固定名称。项目关闭 Canvas 回放、远程配置和普通事件压缩，重放段由 SDK 的 Worker 压缩；部署 CSP 时需允许该 Worker。[页面标记](../frontend/src/App.vue) · [SDK 配置](../frontend/src/rum.js#L50) · [观测云会话重放](https://docs.guance.com/real-user-monitoring/session-replay/web/replay/) · [Action 隐私](https://docs.guance.com/real-user-monitoring/web/tracking-user-actions/)

#### 创作动作的触发条件

业务代码将状态变化交给 `createFunnel`，由适配器调用 `addAction(name, context)`。一次登录用 `flow_id` 标识，一次创作用 `attempt_id` 标识，受理响应返回后才绑定 `task_id`。键盘和按钮提交共用同一入口。[创作归因状态机](../frontend/src/rumFunnel.js#L7)

| 业务动作 | 记录时刻 | 分析用途 |
| --- | --- | --- |
| `login_success` | 显式登录成功，取得服务端身份 | 建立登录流程的分母，刷新恢复不会增加登录数 |
| `prompt_ready` | 一次创作的输入去除首尾 Unicode 空白后首次达到 3–500 个字符 | 区分尚未准备输入与已准备但未提交 |
| `generation_requested` | 通过校验，即将发出创建任务的 POST | 衡量提交意愿，收到响应后才将创作与任务关联 |
| `generation_finished` | 受理响应、轮询或历史刷新首次返回已关联任务的终态 | 区分浏览器观察到的成功和失败；未观察到终态的尝试保留为未知 |
| `image_download_requested` | 用户激活成功图片的下载链接 | 衡量结果被取用的意愿，区分本次创作与历史作品；浏览器保存成功不在观测范围内 |

### 迁移与验证

先为目标业务写出各动作成立的条件，再选择 SDK 回调或业务入口。例如，页面能确认用户激活下载链接，转化率便以“请求下载”为口径。输入只传校验结果，任务只传归因所需的 ID 和状态。端点、采样率和应用标识通过公开配置下发，Nginx 对该配置返回 `Cache-Control: no-store`，完整刷新后生效。[前端 RUM 配置](deployment-configuration-and-operations.md#前端-rum-配置) · [观测云 npm 接入](https://docs.guance.com/real-user-monitoring/web/app-access/#npm) · [Vue 插件](https://docs.guance.com/real-user-monitoring/web/framework-access/#vue)

用 `make test-rum` 验证事件触发和去重，用 `make test-ui` 覆盖 SDK 关闭、初始化失败、上报失败时的登录、提交和下载。部署验收使用 `make verify MODE=rum RUM_MODE=live`，核对请求头注入范围和网关响应，再到观测云查询同一创作的五个动作。漏斗的归属、去重、观察窗口和 DQL 见[创作转化漏斗](#创作转化漏斗)。

## Go API 的 SDK 装配与请求边界

### 设计原则与依据

由应用启动层选择后端、配置 SDK 和管理退出，业务库只通过 OTel API 获取 Tracer 或 Meter。这样，同一套 HTTP、Redis 和业务埋点可以在不同部署中启用或关闭。OTel 要求实现隔离运行期遥测异常，允许对启动配置错误快速失败。本项目将遥测列为可选依赖，导出器配置失败时记录诊断，仅停用受影响的信号；Redis 与业务存储仍是启动检查的一部分。[OTel 库埋点](https://opentelemetry.io/docs/concepts/instrumentation/libraries/) · [OTel 错误处理](https://opentelemetry.io/docs/specs/otel/error-handling/)

请求链路既要说明 HTTP 用时，也要能追到请求返回后执行的任务。HTTP 和 Redis 操作采用现有插桩；队列发布的业务含义和消息上下文由发布者补充。HTTP 使用路由模板，Redis 使用操作名，异常保留类型。这样可按操作比较耗时，同时避免将任务 ID 放入 HTTP 指标维度，或将提示词、命令参数、凭据送入后端。[OTel HTTP Span 语义](https://opentelemetry.io/docs/specs/semconv/http/http-spans/) · [错误记录约定](https://opentelemetry.io/docs/specs/semconv/general/recording-errors/)

### 代码实现

`run` 在业务配置校验后、HTTP 路由和 Redis 插桩装配前调用一次 `telemetry.Start`。它先安装空实现、传播器和 stdout 日志处理器，再构造 Resource，分别初始化 Trace 批处理导出和指标周期导出。本地装配同步完成，启动和就绪检查均无需采集端应答。OTLP 的 HTTP/protobuf 或 gRPC 协议、认证、TLS 和超时由部署配置提供。[API 入口](../cmd/api/main.go#L23) · [SDK 启动](../internal/telemetry/telemetry.go#L92) · [导出器与 TLS 校验](../internal/telemetry/exporters.go)

| 入口 | 实现与采集边界 |
| --- | --- |
| HTTP 请求 | `Observe` 先向 ServeMux 查询路由模板，再将脱敏的请求副本交给 `otelhttp`。Span 和 HTTP 指标共享 `http.route`，未知路径不生成模板。插桩仅收到传播头，业务处理器得到原请求参数、可读请求体和新的上下文。[Observe](../internal/httpx/telemetry.go#L17) · [OTel HTTP Span 语义](https://opentelemetry.io/docs/specs/semconv/http/http-spans/) |
| Redis 与进程 | `redisotel` 记录客户端操作和连接池指标，关闭命令参数，错误仅保留类型和状态。官方 runtime 插桩记录 Go 内存、GC 和 goroutine；在 Linux 和 macOS 上用 OS 计数与单调时钟补充 `process.cpu.time`、`process.uptime`。[Redis 过滤](../internal/telemetry/redis.go) · [进程指标](../internal/telemetry/process.go) |
| 发布任务 | `CreateWithProfile` 建立 `tasks publish`（PRODUCER），用 Propagator 将当前上下文注入 MapCarrier。Lua 在创建任务的同一原子操作中将 JSON 载体写入 Stream 的 `otel_context`。Span 记录实际队列和消息 ID，活动任务配额命中属于正常业务结果。[CreateWithProfile](../internal/tasks/store.go#L117) · [入队契约](../contracts/create.lua) |
| 后台维护与日志 | 每次维护从后台上下文建立 `tasks maintain` 根 Span。业务使用已有 `slog` JSON 输出，有效上下文自动补上 Trace ID 和 Span ID，日志沿 stdout 采集。[Maintain](../internal/httpapi/maintenance.go) · [LogHandler](../internal/telemetry/telemetry.go#L198) · [OTel 日志数据模型](https://opentelemetry.io/docs/specs/otel/logs/data-model/) |

Trace 批处理队列有容量上限，队满时允许丢弃 Span。SDK 故障诊断写 stderr，最多每分钟一条，省略导出错误正文。服务退出先停止 HTTP、维护循环和 Redis，再在同一 5 秒期限内并发关闭两个 Provider。[SDK 关闭](../internal/telemetry/telemetry.go#L164) · [OTel Trace SDK 批处理与关闭](https://opentelemetry.io/docs/specs/otel/trace/sdk/)

### 迁移与验证

接入其他 API 时，先挂载框架和客户端插桩，再检查一次业务提交是否能从 HTTP 入口追到队列发布。发布者应把发布 Span 的上下文随消息写入队列，使消费者在 HTTP 请求结束后仍能恢复上游。检查 Span 属性时，优先选用 `http.route`、`db.operation.name` 等标准字段，执行组等业务特有信息使用项目命名空间。[发布端注入](../internal/tasks/store.go#L117) · [消息写入](../contracts/create.lua)

使用可控 OTLP 接收端核对请求、发布和 Redis Span，再分别关闭 SDK、令端点不可达、令导出队列饱和，验证请求仍能完成且服务能在期限内退出。`make test` 覆盖 SDK 和插桩，`make test-api` 覆盖真实 API 与隔离 Redis 的故障场景。[Go 遥测测试](../internal/telemetry/integration_test.go) · [API 故障测试](../scripts/api_faults.py)

## Worker 链路与推理插桩

### 设计原则与依据

**按操作选择插桩位置。** 框架、客户端和运行时已有合适的自动插桩时优先复用。任务领取、模型加载和终态提交的业务含义稳定，可以手动创建 Span 或记录事件。步骤实现、模型和调度器更换频繁，应把开始、结束、异常处理集中在步骤分发器或模型适配器；新增实现只遵守调用契约。OTel 提供库插桩和 Trace API，这里的步骤接口和模型钩子是项目为降低维护成本所作的选择。[OTel 插桩方式](https://opentelemetry.io/docs/concepts/instrumentation/) · [OTel Trace API](https://opentelemetry.io/docs/specs/otel/trace/api/)

**在每个异步边界显式交接上下文。** Redis 消息和新建的推理进程都不能依赖调用线程的当前 Span。生产端注入、接收端提取，接收端再以提取的上下文开始本次操作。OTel 消息语义约定默认用 Span Link 关联消息创建与处理，也允许单消息处理使用创建上下文作为父级。本项目一次领取一条消息，选择父子关系，使一次生成能沿一棵调用树追到模型。采用动态批处理的服务可用 Links 关联同一批次的多条输入。[OTel 上下文传播](https://opentelemetry.io/docs/concepts/context-propagation/) · [消息 Span 语义](https://opentelemetry.io/docs/specs/semconv/messaging/messaging-spans/)

### 代码实现

单条消息处理时，`Executor.execute` 从 `otel_context` 提取发布端上下文，创建覆盖领取、监督推理、提交终态与 ACK 的 CONSUMER Span。载体缺失或无效时从空上下文开始；pending 消息恢复使用原发布上下文，为本次处理新建 Span 并标记 `t2i.message.recovered`。空轮询不生成消费 Span。[Executor.execute](../worker/t2i_worker/executor.py#L19) · [message_context 与 carrier](../worker/t2i_worker/observability.py)

父进程通过 `spawn` 启动推理子进程，把消费上下文注入进程启动参数；子进程独立初始化 SDK，提取父级并创建 `task execute`。保存图片时，每次 PUT 尝试建立新的 CLIENT Span，将该次尝试的上下文注入请求头，API 的服务端 Span 因而可与重试逐次对应。[父进程入口](../worker/t2i_worker/__main__.py) · [ProcessRunner.run 与 run_task](../worker/t2i_worker/process.py) · [ImageClient.save](../worker/t2i_worker/upload.py)

```text
POST /api/tasks
└─ tasks publish
   └─ process queue:tasks:<group>
      └─ task execute
         ├─ model load
         ├─ pipeline preprocess
         ├─ pipeline inference
         │  ├─ model encode prompt
         │  ├─ model denoise step（每轮）
         │  ├─ model decode latent
         │  └─ model postprocess image
         ├─ pipeline encode（PNG）
         └─ pipeline save
            └─ PUT /internal/tasks/{id}/image（Worker → API）
```

| 插桩位置 | 实现入口 | 维护约束 |
| --- | --- | --- |
| 运行时与基础设施客户端 | `SystemMetricsInstrumentor` 采集进程 CPU、内存、线程和 GC。Redis 在 `execute_command` 统一包装，只在有效上下文中记录命令名；图片客户端逐次记录路由模板、状态码和重试序号。[Worker SDK 装配](../worker/t2i_worker/telemetry.py#L118) · [QueueRedis](../worker/t2i_worker/store.py#L13) · [上传客户端](../worker/t2i_worker/upload.py) | 系统指标复用现成插桩；两个客户端在适配层统一限制字段，避免记录命令参数、实际 URL 和原始异常。每次操作只保留一处插桩。 |
| 语义稳定的业务操作 | 手动标记消息消费、`task execute` 和 `model load`。模型加载记录模型 ID、revision 和实际发现的组件。领取被拒、终态被租约保护拒绝、ACK 延后分别记事件。[执行监督](../worker/t2i_worker/executor.py) · [模型装配](../worker/t2i_worker/process.py#L85) | 用 Span 表示有起止的工作，用事件标记状态变化。正常竞争与执行异常分别处理，异常标记 ERROR 和类型，原异常继续按业务路径传递。 |
| 经常新增或替换的业务步骤 | `Step(name, execute)` 定义调用契约，`Pipeline.run_step` 在分发处统一创建 `pipeline <step>`，随后执行一次步骤函数。四个步骤共用同一包装。[Pipeline.run_step](../worker/t2i_worker/pipeline.py#L30) · [build_pipeline](../worker/t2i_worker/pipeline.py#L47) | 把插桩放在稳定的调度入口。用固定步骤名聚合，避免在每个实现里重复添加开始、结束和异常处理。 |
| 第三方模型内部阶段 | `instrument_denoising` 在父 Span 记录数据或请求 Profile 时包装当前模型实例的方法和轮末回调。钩子按作用域安装，复用已有包装，安装中断时撤销，退出时还原。[实例钩子与计时](../worker/t2i_worker/denoising.py) · [DiffusionModel.generate](../worker/t2i_worker/model.py) | 同一组调用边界供 Trace 和 Profile 使用。保留原参数、返回值、异常及进度回调次数，模型库升级时用边界测试核对这些契约。 |

去噪轮次从 `scheduler.scale_model_input` 开始，到 `callback_on_step_end` 入口结束，包含 UNet、guidance 和调度器更新。`t2i.denoise.unet.duration_ms` 是轮内 UNet 用时。推理父 Span 汇总请求轮数、完成轮数和完成轮次总耗时。发生异常的轮次保留索引、耗时和错误类型，排除在完成汇总之外。轮间准备和进度上报仍计入推理父 Span，PNG 编码单独计时。[轮次计时与汇总](../worker/t2i_worker/denoising.py#L32) · [边界与回调测试](../worker/tests/test_denoising.py)

**计数、日志与资源身份。** 只有 Redis 接受本次终态提交，Worker 才增加 `t2i.worker.task.completed` 并记录直方图 `t2i.worker.task.duration`（秒），仅以 `t2i.task.outcome` 区分结果。耗时从领取前开始，到执行返回为止，排除排队、终态写入和 Profile 导出。ACK 失败后的恢复不会重复计数。排查单次执行使用 Span 或日志中的任务标识，指标维度保持有界。该计数与浏览器的 `generation_finished` 分别反映服务端提交和客户端观察。[记录条件](../worker/t2i_worker/executor.py) · [指标记录](../worker/t2i_worker/observability.py#L75) · [OTel Metrics SDK](https://opentelemetry.io/docs/specs/otel/metrics/sdk/)

父子进程共用服务名和 Pod 身份，以 `t2i.worker.group`、`t2i.worker.role` 和各进程的 `service.instance.id` 区分。每个进程独立装配批处理、周期 Reader 和 stdout 日志关联。子进程先交回业务结果，关闭 SDK 的等待预算为 2 秒；父进程停止读队列、回收子进程并关闭 Redis 后再关闭自己的 SDK。强制终止可能截断活动 Span 或丢失队列中的遥测，任务结果以 Redis 状态为准。[服务与进程身份](deployment-configuration-and-operations.md#服务与进程身份) · [SDK 生命周期](../worker/t2i_worker/telemetry.py) · [OTel Resource 语义](https://opentelemetry.io/docs/specs/semconv/resource/)

### 迁移与验证

先画出请求从入队到结果回写经过的进程边界，对每一跳标出载体、注入点和提取点。本项目可按 `CreateWithProfile → Executor.execute → ProcessRunner.run → run_task → ImageClient.save` 阅读。用一次任务的 Trace 核对 Trace ID 是否连续、每一跳的父 Span 是否指向实际发起者。重投同一条消息时，应能区分两次处理尝试，只有持久化成功的终态才进入完成指标。[发布端](../internal/tasks/store.go#L117) · [消费端](../worker/t2i_worker/executor.py#L19) · [子进程参数](../worker/t2i_worker/process.py#L129) · [推理入口](../worker/t2i_worker/process.py#L25) · [图片上传](../worker/t2i_worker/upload.py)

项目把步骤插桩写在唯一的分发入口。移植时可沿用这个约束：新增步骤只需注册稳定名称和执行函数；上下文管理器负责结束 Span，业务返回值由原调用直接返回。[Pipeline.run_step](../worker/t2i_worker/pipeline.py#L30)

```python
def run_step(self, step, context):
    context.on_step(step.name)
    with observe("pipeline " + step.name, attributes={
        "t2i.pipeline.name": self.name, "t2i.pipeline.step": step.name,
    }):
        return step.execute(context)
```

注册一个新步骤后，启用采样的 Trace 中应出现一个对应的步骤 Span，业务函数只执行一次。替换模型或升级依赖时，用相同输入核对启用和关闭插桩时的返回值、异常与进度回调次数，再核对每轮计时的起点和终点。`make test` 运行本机 Worker 单元测试，只有安装 Python OTel SDK 时才执行模型钩子的 Span 断言。`make test-worker-integration` 在隔离环境中安装锁定的依赖，要求全部 Worker 用例执行，并验证真实 Redis 消息恢复和子进程退出。[Pipeline](../worker/t2i_worker/pipeline.py#L30) · [模型边界测试](../worker/tests/test_denoising.py) · [消息恢复测试](../worker/tests/test_redis_integration.py)

## Worker CPU Profile 与观测云联动

### 设计原则与依据

Trace 用于比较任务各阶段的耗时。若问题已经定位到某一轮去噪，下一步需要的是这轮执行中各 CPU 算子的时间线。应在执行该任务的推理进程内采集，复用 Trace 的轮次边界，并把当时的 SpanContext 写入文件。任务 ID 用于找到文件，Trace ID 和 Span ID 用于确认文件中的具体调用。OTel 定义了 SpanContext 的标识和采样标志；CPU 事件、Chrome Trace 格式和动态启停由 PyTorch 提供。文件元数据及其与 Perfetto 的联动由本项目实现。[OTel SpanContext](https://opentelemetry.io/docs/specs/otel/trace/api/#spancontext) · [PyTorch Profiler](https://docs.pytorch.org/docs/2.6/profiler.html)

采集本身会延长被测推理，压缩和上传还会占用进程、磁盘与网络。按任务启用、只在目标阶段打开 profiler、限制重复调用次数，可以控制采集量。图片成功与文件就绪分别提交，避免把分析文件的上传延迟计入业务完成时间。Worker 负责同一次推理的采集与交付，独立 Profile 服务负责持久化、读取授权、分析工具和回收。两种结果各有状态，文件就绪后可跨 Worker 进程生命周期读取。

### 代码实现

**按边界采集。** 工作台默认关闭采集，勾选后请求携带 `profile: true`。在同一个推理子进程中，`Capture.begin` 创建仅启用 CPU activity 的 profiler，随即暂停采集。模型适配器在提示词编码、去噪轮次、VAE 解码和图像后处理的入口调用 `enter`，在退出时调用 `leave`。每类边界最多记录前两次调用；45 秒是允许新调用进入的窗口，已经进入的调用可执行到返回或抛错。模型加载、PNG 编码和上传可在 Trace 中定位，CPU 文件只覆盖选中的推理边界。[工作台提交](../frontend/src/useStudio.js) · [模型钩子](../worker/t2i_worker/denoising.py) · [Capture.begin、enter、leave](../worker/t2i_worker/profiling.py#L53)

**文件内的链路标识。** `Capture.export` 导出 Chrome Trace 时，在顶层写入 `t2i` 元数据，并保留原始 `traceEvents`。从同一执行上下文取得下列字段，离线下载后仍能核对关联。[span_fields](../worker/t2i_worker/profiling.py#L37) · [Capture.export](../worker/t2i_worker/profiling.py#L148)

| 文件字段 | 用途 |
| --- | --- |
| `task_id`、`group_id`、`worker_id`、`service.instance.id`、`process_id` | 定位业务任务、执行者和推理进程。模型 revision、线程数、步数及 seed 用于比较运行条件 |
| `trace_id`、`pipeline_span_id`、`trace_sampled` | 对应 `pipeline inference` 的上下文。有效标识分别写为 32 位和 16 位十六进制字符串；无有效上下文时两个 ID 留空。采样标志不能证明后端已收到 Span |
| `boundaries[名称].calls` 与 `recorded[]` | 区分实际调用次数与采集次数。每条记录保存调用序号、边界 `span_id` 和失败标志，对应 Perfetto 中的“边界名 #调用序号” |

**文件生命周期。** 图片就绪后可提交成功终态，Profile 有独立的 `queued → capturing → exporting → ready` 状态和 `failed` 分支。子进程先交回业务结果与采集结果，父进程通过 Lua 原子提交终态和 Profile 状态，提交成功才允许子进程序列化、压缩和上传。每个 Worker 同时监管一个 Profile 作业，限制导出时间和文件大小。导出或上传失败只更新 Profile 状态，已提交的图片仍可读取。单个 Worker 在回收采集子进程后才读取下一条消息，容量评估应计入这段占用。[完成契约](../contracts/finish.lua) · [父进程放行与回收](../worker/t2i_worker/process.py) · [导出与上传](../worker/t2i_worker/profiling.py)

Profile 服务复用 Go 的 HTTP、Redis 和运行时插桩，独立负责文件接收、存放、读取和回收。上传接口检查 Worker 凭据、任务及执行归属，以流式校验确认 gzip 完整、Chrome Trace 有 CPU 事件；在独立 PVC 中暂存并重命名文件，再提交 Redis 就绪索引。重复上传按文件摘要判定。删除任务即撤销读取和迟到上传资格，维护循环消费持久化清理记录，服务重启后可继续回收。[服务启动](../cmd/profile/main.go) · [上传与维护](../internal/profiles/server.go#L235) · [格式校验](../internal/profiles/inspect.go#L32) · [状态转换](../contracts/profile.lua)

#### 文件大小与导出期限

每个 Worker 暂存卷为 160 MiB，原始文件须小于 127 MiB，压缩文件上限为 24 MiB。父进程收到业务结果后最多监管导出和上传 24 秒，Redis 从终态提交起保留 32 秒上传期限。Profile 服务最多同时接收两个上传。清理失败时保留重试信息，普通推理可继续执行。[Worker 导出与回收](../worker/t2i_worker/process.py#L239) · [文件导出](../worker/t2i_worker/profiling.py#L148) · [Profile 服务配置](deployment-configuration-and-operations.md#profile-服务配置)

### 迁移与验证

**选择采集预算。** 先用普通 Trace 确定要解释的阶段，再决定采哪类算子、哪几次调用。前两次调用适合比较首轮与紧随其后的轮次；后段才出现的慢调用不在这个样本中。若问题出现在后段，应让采集条件覆盖目标轮次，并在文件中保留总调用数、实际记录的序号和采集窗口，供分析者判断覆盖范围。两次调用、45 秒和文件上限均是本项目的预算，迁移时需按模型和执行环境重新测量。

**测量对业务的影响。** 在相同模型 revision、步数、线程数、输入规格和并发负载下，交替执行开启与关闭 Profile 的多组任务，比较 `pipeline inference` 耗时分布。对开启组，再记录压缩文件大小、业务终态到文件就绪的时间、终态提交到 Worker 可领取下一任务的时间。开启组与关闭组的推理耗时差异反映采集开销；导出和回收用时反映业务终态之后的资源占用。若占用超过服务预算，缩小阶段或轮次范围后复测，同时检查目标轮次的 CPU 事件仍可见。[运行参数与采集记录](../worker/t2i_worker/profiling.py#L53) · [提交与回收顺序](../worker/t2i_worker/executor.py)

**验证交付与故障隔离。** 在 Worker 有效 Trace 上下文及独立 Profile 访问入口均已配置时，执行 `make verify MODE=profile`，核对文件中的 Trace ID、推理 Span ID、已采集调用的 Span ID、Perfetto 中的 CPU 事件和删除后的回收结果。在受控测试中令导出超时，分别断言图片任务成功、Profile 失败、Worker 能继续处理任务。[Profile 浏览器验收](../scripts/profile_browser.cjs) · [Worker 执行与故障测试](../worker/tests/test_execution.py) · [验收配置](deployment-configuration-and-operations.md#profile-服务配置)

#### 观测云高级联动

1. 先在观测云链路查看器打开采集任务的推理 Span，确认 Worker 属性 `t2i.task.id` 对应的入库字段，再为该字段配置高级联动。以查看器字段 `t2i_task_id` 为例，链接模板为 `<cluster.profile_public_origin>/profiles/view?task_id=#{t2i_task_id}&token=<PROFILE_READ_TOKEN>`，使用部署配置中的独立访问地址和 Profile 只读凭据。[高级联动配置](https://docs.guance.com/platform-capabilities/explorer-field-link-config/)
2. 打开已采集任务的联动页面。页面从地址栏移除 token，用同源 Bearer 请求读取详情和文件。只读 token 可访问该部署的可见 Profile，属于访问凭据；链接和入口日志需按此权限保护。工作台会话、Worker 上传凭据和 Profile 读取凭据各有用途。[路由与授权](../internal/profiles/server.go#L63) · [分析页](../internal/profiles/view.js)
3. 在分析页核对 Trace ID、推理 Span ID 和采集边界。例如链路中首轮 `model denoise step` 耗时较长，可将其 Span ID 与边界记录比对，再在内置 Perfetto 搜索 `model denoise step #1`，展开该区间查看 CPU 算子。Trace 轮次索引从 0 开始，Profile 调用序号从 1 开始。文件只覆盖 `recorded[]` 中的调用，未采集轮次仍可用 Trace 比较阶段耗时。[边界展示](../internal/profiles/view.js#L81) · [Perfetto 加载](../internal/profiles/view.js#L262)

浏览历史条目保存任务 ID 和只读 token，同一条目刷新后可恢复分析。将已清理的地址复制到新标签页时，需要从联动重新打开。

文件就绪后，页面自动在同源的 Perfetto 中打开时间线。侧栏提供采集范围、运行参数、边界计数、Span 关联和原始文件下载。加载等待超过 15 秒时，可以继续等待、重新加载或下载文件。下载与分析可分别重试。

工作台会话 Cookie 使用 `/api/` 路径。入口访问日志和 OTel HTTP 属性省略带凭据的 URL。固定 token 授予该部署全部可见 Profile 只读权限。有效联动入口设置 Perfetto 资源 Cookie，已授权的就绪详情请求可续发。浏览器仅向 `/profiles/perfetto/` 路径及其子路径发送该 Cookie，其属性包括 HttpOnly 和 SameSite=Strict。Cookie 值与 Profile 读取 token 相同，应按同一凭据保护。详情与文件接口校验 Bearer 读取凭据，上传接口单独校验 Worker 凭据。工作台原有登录和业务任务归属校验保留。

## 观测数据验收

服务名、版本、部署环境和 Kubernetes 身份由部署层写入 Resource；任务 ID、消息 ID 和用户身份不作为指标标签。端点、协议、采样与队列参数由 `otel.env` 提供，Python 差异集中在 `otel.worker_env`，认证头经 Secret 引用注入。示例默认关闭 RUM 和服务端 SDK。RUM 会话采样、Trace 采样和任务 Profile 选择分别决定三类数据的覆盖范围。示例的 Trace 采样器为 `always_on`；需要各服务遵循上游采样决定时，可配置 ParentBased 采样器。上下文只传播 `traceparent`、`tracestate`。实施时应逐项确认所用语言 SDK 对标准变量的支持和单位。[配置示例](../deploy/config.example.json) · [API 模板](../deploy/k8s/base/api.yaml) · [Worker 模板](../deploy/k8s/base/workers.yaml) · [Profile 模板](../deploy/k8s/base/profile.yaml) · [OTel SDK 环境变量](https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/) · [OTel 采样](https://opentelemetry.io/docs/concepts/sampling/)

在链路、RUM 和 Profile 均已启用的验收部署上，可用一次勾选 Profile 的生成操作核对三类数据。部署启用 RUM 时，`make verify MODE=profile` 同时执行 RUM 的 live 场景。验收前按部署指南配置采样率、传播格式和独立访问地址。[验收配置](deployment-configuration-and-operations.md#profile-服务配置) · [浏览器验收入口](../scripts/t2i.py) · [测试环境要求](development-and-testing.md#测试与验收)

| 从哪里查 | 用什么对应 | 可确认的事实 |
| --- | --- | --- |
| 浏览器与 API | 在本次 `browser.json` 中找到创建任务的 POST，从 RUM 记录的 `traceparent` 取 Trace ID。在观测云按该 ID 查找 API 的 HTTP Span | 请求发出了传播头，接收端可查到相应的服务端操作。RUM 事件上报、重放入库和播放器可用性分别核验。[RUM 浏览器验收](../scripts/rum_browser.cjs) |
| API 与消息消费者 | 用同一报告的 `task_id` 和 `published_context` 找到本次消息。在 Trace 中核对载体的父标识是否对应发布 Span，以及 Worker 消费 Span 是否接续该父级 | 浏览器验收读取并校验 Redis 消息中的 W3C 上下文；API、Worker 的 Span 和带上下文的 stdout 日志需在接收端另行查询。[消息载体验证](../tests/otel_acceptance.py) |
| 推理 Span 与 Profile | 从同一任务的推理 Span 打开高级联动，用 `pipeline_span_id` 和 `boundaries[名称].recorded[]` 中的调用记录对照 Perfetto 时间线 | 浏览器验收检查文件和算子事件，实际从观测云打开联动才能验证目标工作空间的字段配置。若 Trace 中有某轮而文件中没有，先看该边界的调用次数、已录序号和窗口。[Profile 浏览器验收](../scripts/profile_browser.cjs) |
| 业务动作与漏斗 | 用同一 `flow_id`、`attempt_id` 和受理后绑定的 `task_id` 核对动作顺序 | 确认浏览器观察到的创作步骤。网关成功响应只证明本次发送得到了应答，入库结果需按事件 ID 查询。重放段在内存中解压检查隐私，原始重放正文不写入验收记录。[查询观测云事件](#查询观测云事件) |

## 创作转化漏斗

### 事件归属与去重

上下文仅包含 `funnel_schema=1`、`event_id`、`flow_id`、`flow_origin`、`flow_started_at_ms`、`occurred_at_ms`、`event_order`，及适用的 `attempt_id`、`task_id`、`result`、`attribution`。所有动态标识放在上下文。提示词校验只把布尔结果传给适配器；任务观察只提取 ID 和状态，不传密码、Cookie、token、提示词正文、图片 URL 或图片内容到自定义事件。

`flow_id` 按当前标签页的一次登录流程管理，存入 `sessionStorage['t2i.rum.flow.v1']`，刷新后继续使用；成功退出或有效会话 401 清除，下一次显式登录产生新流程。此状态只保存随机标识、任务 ID、时间与去重标志，不缓存待发送事件。恢复登录但缺少有效状态时建立 `flow_origin=restored`，不虚构登录事件，因此不进入本登录漏斗。RUM Session 可以独立变化，归因不依赖 `session_id`。

每次实际发出 POST 都消耗当前创作尝试。后续编辑、再次生成或失败重试创建新 `attempt_id`；未编辑直接再次提交时，在提交前为新尝试发一次 prompt_ready。任务受理响应把返回的 `task_id` 绑定到发出请求时的尝试。只有观察到任务失败终态才上报 `generation_finished` 的失败结果。断网、轮询错误或提交响应丢失时，服务端可能已受理任务，前端提示查询历史，归因状态保留为未知。

已知属于当前流程的任务，即使从历史列表重新打开，仍使用原尝试。其他历史图片、前次登录的任务、提交响应丢失后无法确认归属的任务，下载标记为 history，保留 task_id、不虚构 attempt_id；不补发其生成成功。重复下载不增加自定义事件，原生下载操作照常执行。

发送前保存去重状态，事件采用尽力投递。每个流程最多保留 128 个创作尝试和 128 个外部历史下载去重标识，达到上限后停止记录新的对应归因，不淘汰旧标识造成重复。当前标签页关闭后状态随浏览器清除；不支持跨设备/跨标签页合并流程，复制标签页可能复制浏览器的 sessionStorage，不应当作新的独立登录样本。存储受限时退化到内存，刷新后的关联可能丢失；异常只输出不含输入的诊断。

### 转化率与观察窗口

一个流程的所有步骤共用自登录起 **30 分钟**的转化窗口。按登录时间选取流程，区间为 `[start_ms, end_ms)`；查询应覆盖到 `end_ms + 30 分钟 + 5 秒`（末尾 5 秒覆盖前端初始化期间的事件暂存），并等待实际入库延迟。未覆盖完整观察窗口的结果标为 `provisional=true`，不得用作成熟队列最终转化率。

1. 仅选择目标应用、`action_type=custom`、`funnel_schema=1` 的五种事件，按 `event_id` 去重。重复 ID 的业务字段冲突直接拒绝计算。
2. N1 是登录时间区间内 `login_success` 的去重 flow 数。恢复登录且无登录事件的流程不进入分母。
3. N2 要求登录之后有 prompt_ready；N3 要求同一 attempt 内有序的 prompt_ready → generation_requested；N4 再要求该 attempt 对应的同一 task 首次观察终态为 success；N5 再要求该 attempt/task 的 current_attempt 下载。历史下载排除。
4. 时间必须不倒序，`event_order` 严格递增，全部步骤落在同一个登录窗口内。多次创作可以使流程到达更深步骤，但完整链必须来自同一次创作，不拼接不同尝试或任务。一个流程在每个步骤最多计一次。
5. 相邻转化率为 `Ni / N(i-1)`，从登录转化率为 `Ni / N1`，整体为 `N5 / N1`。分母为 0 输出 null。未知终态只代表未观察到成功，不统计为生成失败。

### 查询观测云事件

在目标观测云工作空间执行以下 DQL，从 RUM 的 `action` 数据源读取五类业务事件的明细。将 `<APPLICATION_ID>` 替换为部署配置的 `rum.applicationId`。核验单次创作时，查询时间范围取自本次浏览器报告；统计一批登录流程时，按上节的观察窗口取数。这条查询返回逐条事件，每行可与浏览器记录的 `event_id` 对照。[观测云 DQL 文档](https://docs.guance.com/dql/)

```text
R::action:(app_id,action_type,funnel_schema,session_id,event_id,action_name,flow_id,flow_origin,flow_started_at_ms,occurred_at_ms,event_order,attempt_id,task_id,result,attribution)
{app_id = "<APPLICATION_ID>" AND action_type = "custom" AND action_name IN ["login_success", "prompt_ready", "generation_requested", "generation_finished", "image_download_requested"]}
ORDER BY time DESC LIMIT 1000
```

在返回明细中核对 `funnel_schema=1`，避免以尚未建立索引的自定义字段过滤事件。通过 Owl 取数时，检查响应的 `success=true`、`partial=false`、`is_running=false`、`sample=1`、`sampling_required=false` 和 `page_info.has_more=false`。单次验收要求完整响应少于 1000 条；达到查询上限或需要续页时，缩小核验范围后重新查询。

逐条核对浏览器 `rum.funnel.ordered_steps` 中的事件 ID、流程 ID、创作与任务归属、结果、时间及顺序。保留查询参数和原始响应。观察窗口未完整覆盖时，可确认已发生的步骤，转化率仍标记为 `provisional`。

转化率的分母仅包含已采集的登录流程。会话采样、SDK 停用、丢包和浏览器存储限制都影响覆盖率；解释变化时，应同时核对观察窗口是否完整及采样配置是否一致。

### 在本地测试漏斗统计规则

`make test-rum` 使用测试用例构造的事件运行漏斗计算。Python 的 `calculate` 按 `event_id` 去重，在 SQLite 内存数据库中创建 `events` 表，写入事件后执行 `tests/fixtures/rum_funnel.sql`。SQL 返回到达各步骤的流程数，Python 再计算相邻步骤和整体转化率。整个测试可离线运行，无需观测云凭据。[测试入口](../scripts/t2i.py#L80) · [SQLite 调用](../tests/rum_funnel_support.py#L50) · [漏斗 SQL](../tests/fixtures/rum_funnel.sql)

例如，用例构造两个登录流程，其中一个完成下载，并模拟一条重复投递的下载事件。预期五步流程数依次为 `2、1、1、1、1`，整体转化率为 50%。这个断言验证去重和归属规则；线上事件是否入库需用上节的 DQL 核对。[统计用例](../tests/test_rum_funnel.py)
