# 部署配置与运维

本手册适用于从源码部署服务、调整运行参数和维护已有环境。首次安装按步骤执行，日常更新和迁移可直接查阅对应章节。

[首次部署](#首次部署) · [部署参数](#部署参数) · [前端 RUM 配置](#前端-rum-配置) · [服务端 OpenTelemetry 配置](#服务端-opentelemetry-配置) · [Profile 服务配置](#profile-服务配置) · [日常操作](#日常操作) · [工作目录与运行记录](#工作目录与运行记录) · [旧队列迁移](#旧队列迁移)

## 首次部署

在构建机取得完整源码后，在仓库根目录执行以下命令。准备 Python 3.11+、Make、支持 Kustomize v5 replacements 的 kubectl、可构建 Linux amd64 的 Docker 或 nerdctl/BuildKit。构建机须能访问锁定的依赖和镜像并登录发布仓库。集群需能拉取该仓库镜像，提供一个 RWX 模型卷、三个 RWO 数据卷，以及足够的 CPU 和内存。工作台和 Profile 各使用一个可访问的公开 origin；需要 TLS 时由平台提供。

1. 执行 `make init`。在 `deploy/config.local.json` 填写 context、namespace、仓库、两个公开地址和端口、存储类及副本数。检查模型来源和资源预算。按需填写 `deploy/secrets.local.json`。各字段见[部署参数](#部署参数)，集群凭据的创建与导入见[凭据](#凭据)。再次执行 init 仅创建缺少的文件。
2. 执行 `make setup`、`make render`。查看命令打印的运行目录，检查最终 Service、配置引用、镜像和副本。离线预览使用标签，实际部署要求经过核验的发布摘要。示例预览使用 `make render-example`。
3. 执行 `make build`、`make publish`。构建四个镜像，推送并按摘要回读核对，与源码指纹和不可变产物 ID 绑定。发布记录保存在 `.runtime/state/release.json`。
4. 执行 `make prepare`。创建或复用 namespace、四个 PVC 和凭据，使用刚发布的 worker 镜像检查模型卷。已有完整模型时直接校验；新卷从 `storage.model_source` 校验或下载锁定版本，在卷内暂存并校验后发布。已有正式目录校验失败时保留现场并报告失败。模型探针以部署使用的 UID 65532 运行。
5. 执行 `make deploy`。命令校验最终清单、凭据、归属和模型，按依赖顺序应用并核对当前 Pod 与发布身份。将公开入口接到 frontend 与 Profile Service。frontend NodePort 使用 Local 流量策略，访问节点需有就绪 frontend。
6. 执行 `make verify` 验证登录、真实推理、PNG、历史、删除及物理回收。在浏览器打开 `cluster.public_origin`，使用配置的用户名和应用密码登录。浏览器验收需要 Node、npm 和兼容 Chromium。先执行 `make setup-dev` 安装项目依赖，再执行 `make browser-install` 安装 Chromium，或在 `development.browser_executable` 指定已有浏览器。执行 `make verify MODE=browser` 验收页面流程。验收 [Profile](#profile-服务配置) 前，启用 Worker Trace 以生成链路标识；启用 [RUM](#前端-rum-配置) 后可执行 `make verify MODE=rum`。成功记录在每次独立的运行目录。后端遥测入库需另行核对。

## 凭据

| 操作 | 读写方向 |
|---|---|
| `make credentials ACTION=ensure` | 首次由本地创建或生成项目凭据；生成值先写本地，再写集群。已有合法集群 Secret 时可复用；本地已有不同值则停止并指明冲突字段 |
| `make credentials ACTION=import` | 在明确的目标集群读取凭据，覆盖本地管理字段。要求读取权限 |
| `make credentials ACTION=push` | 按本地值创建或更新项目管理的 Secret，使用 resourceVersion 防止覆盖并发变更。随后执行 deploy 使引用它们的容器更新 |

`APP_PASSWORD` 用于登录，`WORKER_TOKEN` 用于内部上传，`PROFILE_READ_TOKEN` 用于独立 Profile 联动读取。Profile token 至少 24 字节且与 worker token 不同。启用 `otel.use_headers` 时在秘密文件填写 `OTEL_EXPORTER_OTLP_HEADERS`。kubeconfig 和镜像仓库凭据由平台管理。独立调用 credentials 前需已有目标 namespace；首次安装首选 prepare。

## 部署参数

普通参数在 `deploy/config.local.json` 维护，凭据在 `deploy/secrets.local.json` 维护。`make init` 使用[配置示例](../deploy/config.example.json)初始化本地文件。`deploy/k8s/` 模板把参数映射为 ConfigMap、Deployment、Service 和 PVC，`make render` 将最终清单写入 `.runtime/runs/<运行编号>/rendered/`。业务进程中的环境变量由该过程派生；不要手工编辑派生产物。源码中的固定输出尺寸、依赖锁、模型清单按各自职责版本化。

| 配置组 | 用途与约束 |
| --- | --- |
| `rum` | 可选的前端公开客户端配置。启用、采样、重放、应用标识和传播类型见 [RUM 接入](#前端-rum-配置)。部署时生成前端专属 ConfigMap；不含服务端凭据，不进入构建 bundle。 |
| `otel.environment`、`otel.version`、`otel.env`、`otel.worker_env`、`otel.use_headers` | 环境和版本用于 Resource，共享 SDK 参数由 `env` 提供，Python 可用 `worker_env` 覆盖。示例默认关闭 SDK，认证头通过应用 Secret 注入。[服务端 OpenTelemetry 配置](#服务端-opentelemetry-配置) |
| `cluster.context`、`namespace` | 必须明确的 Kubernetes 目标；空 context 只能执行离线操作。 |
| `cluster.public_origin` | 浏览器实际协议、主机与端口，不带路径。API 的 Origin 检查及 Secure Cookie 使用此值。TLS 在外层终结。 |
| `cluster.profile_node_port`、`cluster.profile_public_origin` | Profile 独立 NodePort（0 为 ClusterIP）与浏览器访问 origin；必须与工作台端口及 origin 分开。用于独立联动与浏览器验收，见 [Profile 服务配置](#profile-服务配置)。 |
| `cluster.node_port` | frontend NodePort，30000–32767；显式 0 生成 ClusterIP，由外部入口或转发访问。API 始终为 ClusterIP。 |
| `cluster.storage_class` | 新 PVC 的存储类，空值使用集群默认；不用于迁移或更换既有卷。 |
| `cluster.application_secret` | 应用 Secret 名称。prepare 和 credentials 负责准备；deploy 按 UID/resourceVersion 协调轮换。 |
| `cluster.image_pull_secret` | 平台预先准备的镜像拉取凭据名称；公开仓库可留空。 |
| `cluster.trusted_proxy_cidrs` | API 信任哪些直接连接方传入的单个 `X-Forwarded-For` 地址。Nginx 覆盖该头；只填写实际隔离的前端代理地址范围，不能无条件信任所有来源。空列表忽略此头，此时登录限流按代理地址共享。 |
| `build.engine`、`platform` | docker 或 nerdctl；目前推理依赖锁仅支持 linux/amd64。 |
| `build.registry`、`tag` | 应用镜像仓库前缀及标签，生成 `<registry>/<api或worker或frontend或profile>:<tag>`；构建前必须填写前缀。发布从不可变构建产物创建唯一 `publish-<随机值>` 标签，部署使用验证后的摘要，不依赖共享构建标签。 |
| `build.base_images` | 通常留空；镜像源差异可按 `deploy/images.lock.json` 的键覆盖，仍须包含 sha256 摘要。不得使用浮动标签。 |
| `build.goproxy`、`pip_index` | 构建时的依赖源；不允许把凭据嵌入 URL。锁文件的版本与摘要始终生效。 |
| `build.offline_wheels` | true 时 worker 从 `.runtime/cache/resolved-wheels/*.whl` 离线安装，仍进行 hash 校验。准备入口为 `make worker-wheels`。 |
| `build.buildkit_host` | nerdctl 连接已运行的 BuildKit 地址，空值使用工具默认。脚本不修改共享构建器或镜像仓库配置。 |
| `application.username`、`groups` | 单账号用户名；两个不同执行组（1–63 个小写字母、数字或连字符，首尾为字母或数字），队列键使用 queue:tasks: 前缀，同步生成 API 路由和 worker 的 GROUP_ID。Deployment 选择器保持固定。 |
| `application.queue_timeout`、`retention`、`cleanup_interval` | 正数 Go duration，例如 30m、168h、5s；分别控制排队到期、历史保留及回收周期。 |
| `application.max_active`、`inference_steps`、`torch_threads` | 每账号活动任务上限、实际推理步数（1–100）、CPU 推理线程数。 |
| `application.lease_ms`、`execution_timeout_ms` | worker 租约和硬执行上限；毫秒，至少 3000 / 1000。超限会终止推理进程。 |
| `storage.artifacts`、`redis`、`models`、`profiles` | PVC 请求容量，不能借此缩小、更换或删除已有存储。 |
| `storage.model_source` | 本机固定模型目录，默认 models/tiny-sd。下载和导入使用同一目录，不参加普通源码同步。 |
| `resources.<组件>.requests/limits` | api、frontend、redis、worker、profile 的 CPU/内存；由部署清单实际消费。model_check 独立控制模型校验/导入 Pod，默认请求 100m/64Mi、限制 500m/128Mi，仅流式校验文件，不加载 torch 或模型权重。 |
| `development.frontend_host/port`、`api_target` | Vite 开发监听及 `/api/` 代理目标，不进入浏览器 bundle。开发 API 的 public_origin 必须匹配开发页面地址。 |
| `development.browser_executable` | 可选 Chrome 可执行文件路径；空值使用 `make browser-install` 安装的 Chromium。 |
| `sync.host`、`directory` | 显式 SSH 目标和工作目录，仅 `make sync` 使用；目标目录固定在项目工作区内，不隐式切换环境。 |
| `acceptance.wait_margin_seconds` | 验收等待余量，正整数秒，默认 60。任务等待预算统一推导为 ceil(queue_timeout + execution_timeout_ms/1000 + cleanup_interval + 此余量)，传入 HTTP 和浏览器验收，默认 2765 秒。 |
| `acceptance.base_url` | 验收工具实际连接地址，必须能访问 frontend。HTTP 验收可使用不同地址并发送 public_origin，但 HTTPS public_origin 必须配 HTTPS 验收地址，以便发送 Secure 会话 Cookie；普通 HTTP 转发仅适用于 HTTP 部署。浏览器验收地址必须等于 public_origin，在连接前检查。两条验收路径均在删除前从指定集群核验本次任务身份，地址可访问或凭据相同不代表目标相同。 |

`deploy/*.local.json`、`.local/`、`.env*`、`.runtime/`、模型、图片、依赖缓存、前端构建产物受 Git 忽略规则保护，并从普通源码清单、同步与镜像上下文中排除。凭据只能放在指定秘密位置或已有凭据管理系统；任意命名的源码文件不会自动变成秘密文件。worker 离线构建只额外纳入受控目录下的 `.whl`。

配置变更在下一次对应 Make 操作生效：运行参数执行 deploy，构建参数先 build/publish，Vite 参数重启 dev-frontend。依赖完整性由 npm lock、Go sum、Python requirements.lock 和镜像摘要共同保证。

### 副本、排空与探针

`replicas` 显式维护 redis、api、profile、worker-a、worker-b、frontend。前三个组件有持久化单实例和后台维护限制，各支持 0 或 1。worker 每个 Pod 有独立 consumer ID，同组共享 Stream；frontend 与各组 worker 支持非负整数。在线 API/Profile 需要 Redis，在线 worker 和 frontend 需要 API。两个组名仍参与 API 轮询，停止某组可能使该组队列超时。完整业务验收需启用两组。

`application.worker_drain_seconds` 为收到终止信号后允许当前任务继续执行的秒数（1 至 86400）。任务自身期限和租约继续生效。Pod 宽限期另加 45 秒用于终态提交、已提交任务的可选 Profile 导出、子进程回收和短时遥测关闭。未认领消息保留 pending，终态提交后才 ACK。无法确认提交时由已有队列状态机处理。

development、sync、acceptance 可省略。验收连接地址为空时使用 cluster.public_origin。环境专用配置与秘密文件、写入临时文件均排除在源码清单、Git、镜像上下文、同步包和同步备份之外。

## 前端 RUM 配置

1. 在目标配置的 `rum` 对象设置 `enabled=true`，填写 `applicationId`、`clientToken`、`site`、`service`、`env` 和 `version`。`site` 使用不带路径或凭据的 HTTP(S) origin。`clientToken` 会公开给浏览器，只能填写客户端采集 token。
2. `sessionSampleRate` 和 `sessionReplaySampleRate` 均为 0–100 的整数，后者是已采样 Session 中的重放比例。`trackUserInteractions` 控制交互 Action，`traceType=w3c_traceparent` 用于同源 API 的链路传播。
3. 仅变更公开参数时执行 `make deploy`。部署生成带内容哈希的 ConfigMap，浏览器完整刷新后从 `/rum-config.json` 读取新值。停用时将 `enabled` 设为 `false`，部署并刷新。前端源码或 SDK 依赖变更时，先执行 `make test-rum`、`make test-ui`，再构建和发布 frontend 镜像。
4. 验收部署须开启 RUM。完整验收要求 `sessionSampleRate=100`、`sessionReplaySampleRate=100` 和 `traceType=w3c_traceparent`，以便每次检查会话、实际重放段和同源请求头。执行 `make verify MODE=rum` 验证正常联网、关闭、初始化失败和上报故障四种场景。单独验证时设置 `RUM_MODE` 为 `live`、`disabled`、`init-failure` 或 `report-failure`。故障由测试浏览器注入，正常联网场景向配置的网关发送事件和重放。入库核对方法见[观测数据验收](inference-service-observability.md#观测数据验收)。

## 服务端 OpenTelemetry 配置

Go API、Go Profile 服务和 Python Worker 共用部署配置中的 `otel` 对象。共享端点、采样和导出参数在 `otel.env` 中维护。两个 Worker 执行组在此基础上应用 `otel.worker_env`，同名变量以 Worker 配置为准。

### 启用与部署

1. 在目标环境的 `deploy/config.local.json` 中设置导出参数。示例默认关闭 SDK。启用时在 `otel.env` 中将 `OTEL_SDK_DISABLED` 设为字符串 `"false"`，填写接收端地址和协议。三个服务共用 HTTP/protobuf 时可以使用同一地址。若 Go 服务使用 gRPC，需在 `otel.worker_env` 中为 Worker 指定 HTTP/protobuf 及相应地址。
2. 接收端需要请求头认证时，启用 `otel.use_headers`，在 `deploy/secrets.local.json` 填写 `OTEL_EXPORTER_OTLP_HEADERS`。证书参数引用容器内路径，使用自定义证书时需将对应文件只读挂载到使用它的容器。
3. 在仓库根目录执行 `make render`，核对 API、Profile 和两组 Worker 清单中的端点、协议、服务名和 Secret 引用。仅调整运行配置时执行 `make deploy`，Pod 替换后生效。若同时修改了源码或依赖，先按部署流程构建并发布对应镜像。[配置示例](../deploy/config.example.json) · [API 模板](../deploy/k8s/base/api.yaml) · [Profile 模板](../deploy/k8s/base/profile.yaml) · [Worker 模板](../deploy/k8s/base/workers.yaml)

### 导出与传播参数

| 变量 | 配置语义 |
| --- | --- |
| `OTEL_TRACES_EXPORTER`、`OTEL_METRICS_EXPORTER` | 各信号可选 `otlp`（默认）或 `none`。不支持的选择器关闭对应信号并记录诊断。业务日志使用 stdout JSON。 |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | HTTP 通用端点由 SDK 追加信号路径。例如基础地址为 `http://collector:9529/otel` 时，Trace 与指标分别发往 `/otel/v1/traces` 和 `/otel/v1/metrics`。信号专用的 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` 和 `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` 优先，使用 HTTP 时须填写完整 URL。 |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | 信号专用的 `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` 和 `OTEL_EXPORTER_OTLP_METRICS_PROTOCOL` 优先。Go 和 Python 的协议支持见下表。 |
| `OTEL_TRACES_SAMPLER`、`OTEL_TRACES_SAMPLER_ARG` | 示例显式使用 `always_on`。需要继承上游采样决定时选用 `parentbased_*` 采样器。比例采样可显式设为 0。 |
| `OTEL_PROPAGATORS` | 应用默认使用 `tracecontext`，传播 W3C `traceparent`、`tracestate`。`none` 关闭传播；其他值记录诊断并采用 `tracecontext`。 |
| `OTEL_BSP_*`、`OTEL_METRIC_EXPORT_INTERVAL`、`OTEL_METRIC_EXPORT_TIMEOUT` | 分别控制 Span 批处理和指标周期导出。队列与批次以 Span 数量计，调度周期和超时以毫秒计。示例共享指标周期为 10000 毫秒。 |

#### Go 与 Python 的差异

| 配置或行为 | Go API、Profile 服务 | Python Worker |
| --- | --- | --- |
| OTLP 协议 | 支持 `http/protobuf` 和 `grpc`，默认前者。默认 HTTP 端口为 4318，gRPC 为 4317。 | 仅支持 `http/protobuf`。 |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | 单位为毫秒。 | **单位为秒**。示例在 `otel.worker_env` 中设为 `"1"`。同一示例中的 `OTEL_METRIC_EXPORT_TIMEOUT="1000"` 仍以毫秒计。 |
| `OTEL_SDK_DISABLED=true`（大小写不敏感） | 停用 SDK。传播器已在启动时安装，已有上下文的传播仍受 `OTEL_PROPAGATORS` 控制。 | 同时停用 SDK 和传播器。 |
| 批处理与指标默认值 | SDK 默认 Trace 队列 2048、批次 512、调度周期 5000 毫秒、导出超时 30000 毫秒。指标 Reader 默认周期 60000 毫秒、超时 30000 毫秒。 | 示例将 Worker 队列设为 512、批次设为 128。可按推理进程寿命调整导出周期和批次大小。 |
| 退出时的等待期限 | HTTP 优雅关闭预算为 15 秒。Trace 和指标 Provider 随后共享 5 秒关闭预算。 | 监督进程和各推理子进程独立装配 SDK，每个进程关闭 Provider 的默认等待预算为 2 秒。 |

OTLP 导出参数按信号专用值、通用值和 SDK 默认值的顺序取值。例如，`OTEL_EXPORTER_OTLP_TRACES_TIMEOUT` 优先于 `OTEL_EXPORTER_OTLP_TIMEOUT`。两个实现均使用官方导出器处理认证头、证书和压缩。Go 导出器还支持 `INSECURE`，端点显式指定的 HTTP 或 HTTPS scheme 优先。Go 启动层校验显式配置的 CA 和客户端证书对，校验失败时关闭对应信号。Python 启动层检查证书路径，Trace 和指标分别初始化。[Go SDK 装配](../internal/telemetry/telemetry.go) · [Go 导出器](../internal/telemetry/exporters.go) · [Worker SDK 装配](../worker/t2i_worker/telemetry.py) · [OTLP 配置规范](https://opentelemetry.io/docs/languages/sdk-configuration/otlp-exporter/)

Go SDK 默认使用 `parentbased_always_on` 采样器，支持 `always_on`、`always_off`、`traceidratio` 和相应的 `parentbased_*` 策略。非法采样参数按 SDK 规则诊断并回退。

Go SDK 支持 `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE`、`OTEL_EXPORTER_OTLP_METRICS_DEFAULT_HISTOGRAM_AGGREGATION` 和 `OTEL_METRICS_EXEMPLAR_FILTER`。每个 instrument 默认最多保留 2000 个属性集，超限归入 `otel.metric.overflow`。HTTP 耗时和路由模板默认采集，请求和响应体积指标可用 `OTEL_GO_X_HTTP_METRICS_OPTIN` 启用。Span 属性、事件和 Link 的数量限制遵循锁定 SDK 的配置。[Go 依赖版本](../go.mod) · [Go SDK 1.48.0](https://github.com/open-telemetry/opentelemetry-go/tree/v1.48.0) · [Python 依赖锁](../worker/requirements.lock)

### 服务与进程身份

| Resource 属性 | 配置来源与查询用途 |
| --- | --- |
| `service.name` | `OTEL_SERVICE_NAME` 取自 Pod 的 app 标签。两个 Worker 执行组共用 `t2i-worker`。 |
| `service.version`、`deployment.environment.name` | 分别来自 `otel.version` 和 `otel.environment`，用于按部署版本和环境查询。 |
| `service.instance.id` | Go 部署模板启用 `OTEL_GO_X_RESOURCE`，由 SDK 默认 Resource 生成实例 UUID，显式 Resource 属性可覆盖。Worker 监督进程和每个推理子进程独立生成 UUID，同一进程的 Trace 与指标共用该值。 |
| `t2i.worker.group`、`t2i.worker.role` | Worker 分别取运行时 `GROUP_ID` 和进程角色 `supervisor` 或 `inference`，用于区分执行组、监督进程和推理进程。 |
| `k8s.*`、`host`、`pod_name`、`pod_namespace` | Pod、命名空间和节点来自 Downward API，Deployment 和容器名来自 Kustomize replacements。三个观测云兼容标签分别复用节点名、Pod 名和命名空间。按主机关联时应核对节点名与 DataKit 的主机标识。 |

Kubernetes 按容器环境变量的声明顺序展开引用，供 `OTEL_RESOURCE_ATTRIBUTES` 使用的变量需在它之前声明。[部署模板维护](development-and-testing.md#维护部署模板) · [Kubernetes Resource 语义](https://opentelemetry.io/docs/specs/semconv/resource/k8s/)

## Profile 服务配置

`make credentials ACTION=ensure` 创建项目独立 Secret `t2i-profile-access`，重复执行复用原值。Worker 上传使用既有 `WORKER_TOKEN`，联动读取使用 `PROFILE_READ_TOKEN`。读取 token 由获授权的配置人员在准备凭据的部署目录查看 deploy/secrets.local.json，复用集群已有值时显式执行 make credentials ACTION=import。停止和重启保留 `profiles` PVC 和 Redis 状态。容量及资源预算在 `deploy/config.example.json` 的 `storage.profiles`、`resources.profile` 中维护。

`cluster.profile_node_port` 配置 Profile 独立 NodePort（示例为 30089，0 表示 ClusterIP）；`cluster.profile_public_origin` 配置浏览器实际访问的 Profile origin，用于联动及浏览器验收，必须与工作台 origin 不同。目标环境部署前填写可访问的地址，并确认端口空闲。使用 ClusterIP 时由平台提供独立入口，工作台不代理。Profile NodePort 使用默认 Cluster 流量策略，可经任意可达节点转发。

Profile 镜像通过 [固定版本下载脚本](../scripts/download_perfetto.py) 校验官方 UI 压缩包 SHA-256。受限构建环境可将同一压缩包预放到 `.runtime/cache/perfetto/perfetto-ui.zip`，构建仍校验同一摘要。该缓存与项目源码分开传递。

在配置的两个 origin 可从浏览器访问后，执行 `make verify MODE=profile`。该验收核对文件中的 Trace ID、推理 Span ID 和已采集边界的 Span ID，要求 Worker 生成有效的 Span 上下文。部署已启用 RUM 时，该命令同时执行 RUM 的 live 场景，需要满足[前端 RUM 验收配置](#前端-rum-配置)并能访问采集网关。若还要从观测云的链路查看器打开该任务，需对相应 Span 采样并确认已入库。

## 日常操作

| 命令 | 生效范围与完成条件 |
|---|---|
| `make build COMPONENT=frontend`、`make publish COMPONENT=frontend` | 单独构建和发布前端镜像。静态资源用 `make build-frontend-assets` |
| `make deploy` | 使用当前配置和已发布镜像，收敛副本和 Pod 模板。仅改运行配置无需重建 |
| `make release` | 顺序执行全量 build、publish、deploy |
| `make stop` | 先停前端，两组 worker 一起停止领取并等待在途任务，再停 Profile、API、Redis。等待实际 Pod 退出，保留 Secret、PVC 及数据 |
| `make start` | 按配置当时的规模启动已有服务。停机期间修改镜像、env 或其他 Pod 模板请执行 deploy |
| `make restart` | 按操作开始时在线规模排空、替换并恢复服务。已停的继续保持 0。操作中断后再次执行 restart，使用同一集群操作记录恢复原规模 |
| `make inspect`、`make forward` | 查看项目资源，或将明确配置的 HTTP localhost 入口转发至 frontend |
| `make verify MODE=http` | 默认模式。分别记录每个已配置执行组的真实推理和回收结果。验收前后比较候选镜像、各 Pod 和配置身份。需要的组件为 0 时提示前提不足。超时保留任务 ID，先检查任务实际终态 |

维护命令使用目标 namespace 中的项目 Lease。为操作账号授予 Lease 的 get/create/update 权限，以及对应步骤所需的资源读取、apply、scale、pods/exec 权限。已中断的操作可能完成部分步骤，解除故障后重试。生命周期命令保留数据卷。重建或数据重置应独立核对资源 UID、PV 实际存储及其他消费者。

## 工作目录与运行记录

项目配置和凭据由使用者维护，缓存、发布状态、验收记录和同步备份由 Make 命令写入各自目录。

| 位置 | 生成者与消费者 | 保留和清理条件 |
| --- | --- | --- |
| `deploy/*.local.json` | 使用者通过 make init 创建并维护；Make 操作读取明确 CONFIG | 当前环境配置，不入库、不默认同步。先另行安全备份再移除；不能从旧测试记录推断当前环境。 |
| `.runtime/cache/ops-venv` | make setup 创建；Make 调用其中 Python | 可用 make clean-cache 清理，再 make setup 重建。 |
| `.runtime/cache/go-build`、`go-mod` | Go 构建和测试 | 可清理；下一次测试/构建重新生成，可能需要联网下载锁定依赖。 |
| `.runtime/cache/resolved-wheels` | make worker-wheels 下载；离线 worker 构建读取 | 可重新下载，但离线机器清理前确认可以再次取得相同锁定 wheel；清理后离线构建不能直接继续。 |
| `.runtime/cache/incoming-*` | make sync 在远端接收、核验；成功后自动清除 | 未完成同步先检查备份及现场，不与同步并发清理。 |
| `.runtime/state/release.json` | make build/publish 更新；publish/deploy 校验使用 | 当前构建/发布状态，引用不可变镜像和构建记录。不是缓存；丢失后必须重新构建发布，不能手填摘要伪造来源。 |
| `.runtime/state/deployment-state.json` | make deploy 成功后写入 | 最近部署的明确 context/namespace、PVC 和发布身份；不是其他环境的状态。 |
| `.runtime/state/source-manifest.json`、`synced-source.json`、`sync.lock` | make snapshot、sync | 同步漂移检测和互斥所需，不能作为缓存清除，也不能重写以掩盖远端未保全修改。 |
| `.runtime/state/latest/*.json` | 每次有运行记录的操作开始时更新；人员或自动化查看结果 | 仅含 run_id 和记录路径，不保存成功副本。按动作、目标、配置路径区分；失败尝试也更新对应索引。 |
| `.runtime/runs/<编号>/` | 构建、清单生成、测试、验收；每次独立目录 | run.json、源码清单、日志和子步骤结果用于审查。保留当前发布状态引用的构建记录及需要追溯的验收记录；归档时保持整次记录与引用关系。无自动过期删除。 |
| `.runtime/runs/<编号>/rendered/` | make render 或部署装配 | 可从配置重新生成，但属于该次操作的派生产物；run.json 记录配置来源、源码、生成时间和使用的镜像引用。不是独立配置入口。 |
| `.runtime/backups/sync/<编号>/` | make sync 在覆盖源码前复制并逐文件核验 | 用于恢复，独立于缓存。确认迁移完成、后续备份可恢复且不再依赖该副本后才人工归档或移除。 |
| `.runtime/backups/` 中其他快照 | 明确的迁移或维护操作 | 同样先核对来源、完整性及恢复用途，再决定保留周期；不自动删除。秘密备份必须另行保护，普通源码快照不包含凭据。 |

运行编号包含 UTC 开始时间、动作和随机标识；run.json 内时间带时区。源码指纹为完整公开文件清单的规范化 JSON SHA-256，同时保留清单；它不包含 .local、.runtime、模型或业务数据。配置记录绝对来源路径、文件摘要和实际使用配置摘要，不复制配置内容。UI 测试会覆盖部分构建参数以隔离镜像，因此两种配置摘要用途不同。

构建记录中的 `artifacts`、组件 artifact.json 与 state/release.json 共同指向该次日志。正式 build 自动创建独立运行目录；test-ui 明确传入本次测试的 build/ 输出目录及独立 release.json，不修改正式发布状态。

验收在读取凭据前创建 run.json，最初 passed=false；成功、异常或可捕获中断均更新该次记录。强制杀进程可能留下 running，应视为未完成。实际部署镜像读取成功后保存 Deployment 引用、Pod UID 及容器 imageID；不可读取时保留 null 与失败阶段，不将本地发布记录表述为现场事实。子报告的成功不代替 run.json 的总体成功。验收还保存 final_deployed_images；开始和结束都必须与当前源码的有效发布身份一致，运行中发生版本、容器或源码变化时拒绝通过。

部署验收的 `binding.json` 保存删除前从目标 Redis 读取的任务身份、归属用户、创建时间、执行组、描述和状态，以及 context、namespace、API/Redis Deployment UID、核验时间和本次 run_id；最终也纳入 run.json 的 target_binding。绑定前复核配置文件及有效配置摘要，拒绝运行中切换目标。总体验收要求终态绑定与本次任务、运行编号及最初检查的 Deployment UID 一致，之后再核验持久化及文件回收。旧报告没有这些证据时不能追溯补写为已经完成目标绑定。

### 缓存清理

1. 停止本工作区的构建、同步、测试和开发进程，再执行 `make clean-cache`。清理范围为 `.runtime/cache/`。
2. 执行 `make setup` 重建工具环境；离线 Worker 构建还需执行 `make worker-wheels`。前端的 `node_modules` 和 `dist` 由 npm 和前端构建单独维护。

### 已有工作区升级

1. 暂停并发项目操作，执行 make migrate-runtime。它把旧根目录的 release.json、deployment-state.json、synced-source.json、source-manifest.json 复制到 state/ 并核验字节一致，已有新状态不覆盖。状态格式校验仍由后续入口负责，迁移不会使过期构建变成有效发布。
2. 原文件、历史测试配置、审核脚本、日志和证据保持原位置、原内容；state/legacy-index.json 与 legacy-configs.json 另行记录历史用途和迁移关系。历史配置不自动成为当前配置，旧的文件链接仍有效。
3. 执行 make setup 创建新的 cache/ 工具环境。旧 ops-venv、Go 缓存等不会被 Make 使用，也不会被 make clean-cache 自动移除；确认无需保留后可按清单单独处理，不能连同旧根目录的状态和恢复材料一起删除。
4. 为当前环境明确准备 .local 配置后使用新入口。同步可只读识别旧基线；新基线和备份按新布局写入。不要并发运行新旧同步脚本。

不提供整体删除 `.runtime` 的常规入口。目录被 Git 忽略仅表示不提交，不表示其中的发布状态、同步基线和恢复材料可以随意丢弃。

## 旧队列迁移

已有 `tasks:<group>` 队列的部署需要维护窗口，先保全 Redis 持久化备份并核对可恢复性。保持现有执行组名称，不在同一次迁移中移除仍有消息的组。更新后的 API/worker 遇到旧执行队列会拒绝初始化，避免将旧 pending 静默遗弃。

1. 先完成新版本 `make build`、`make publish`，并补齐配置中的 `resources.model_check`。
2. 执行 `make stop`，停止入口及写入并保留 PVC。
3. 执行 `make migrate-queues`。该入口检查 API/worker 已停止，单独启动 Redis，将配置中各组的旧 Stream 原子重命名为 `queue:tasks:<group>`。Redis 保持运行，其他服务保持停止。已有目标键导致拒绝，已迁移的重复执行不重复修改；与状态索引发生冲突的旧数据需要先按备份核验恢复。旧死信流 `tasks:dead` 保留，不作执行队列迁移。
4. 执行 `make deploy`，同时启用新 API 与 worker，随后 `make verify`、`make test-browser`。不要在新前缀数据上重新启动旧镜像。

重命名保留 Stream 消息 ID、消费组和 pending；暂停期间过期的运行任务会由现有租约机制标记失败，后续任务继续处理。配置中未包含的旧执行组不会被删除或自动消费，必须在迁移前核对其任务。
