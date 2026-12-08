# 项目开发与测试

从仓库根目录开始。本地开发与测试使用独立夹具，部署验收使用目标配置中指定的集群和服务地址。

[本地开发](#本地开发) · [同步完整工作区](#同步完整工作区) · [依赖维护](#依赖维护) · [维护部署模板](#维护部署模板) · [测试与验收](#测试与验收) · [发布验收](#发布验收)

## 本地开发

开发起点是本仓库完整源码。先按[部署指南](deployment-configuration-and-operations.md#首次部署)准备工具、执行 `make init`、`make setup` 和 `make setup-dev`。

### 代码入口

- `frontend/src/App.vue` 负责页面，`useStudio.js` 管理会话、请求、轮询和删除反馈。通过 Vue 响应式状态更新 DOM，不在 Go 中拼接页面。
- `frontend/src/rum.js` 管理可选 RUM 加载及身份同步；`rumSdk.js` 动态引入锁定 SDK。接入与定向验证见 [RUM](deployment-configuration-and-operations.md#前端-rum-配置)。
- `frontend/vite.config.js` 提供业务 API 的开发代理。生产镜像由 `deploy/docker/frontend.Dockerfile` 构建，Nginx 只代理 `/api/`，Profile 通过独立 Service 提供分析页面及同源下载，内部上传使用集群内服务地址。完整 Profile 浏览器流程通过 `make verify MODE=profile` 验证部署目标。
- `internal/httpapi` 提供业务接口，`worker/` 执行 CPU 推理，`contracts/` 保存共享状态机。业务数据和接口契约见[架构](system-architecture-and-task-api.md)。
- `Makefile` 只编排；`scripts/t2i.py` 分派操作，`scripts/ops/` 分别负责配置、生成清单、构建生命周期和同步。环境差异进入配置，不另建部署实现。

### 日常修改

1. 配置 `development.api_target` 为已获授权且可达的 API，API 的公开 Origin 需匹配开发页面地址（默认 http://127.0.0.1:5173）。执行 `make dev-frontend` 获得热更新；Ctrl-C 停止。开发代理不改变生产 API 的认证或 Origin 限制。
2. 无后端环境时可直接改代码并执行 `make test-ui`，它自动启动本地 Docker 中的当前 API、Redis、生产前端和推理夹具；不需要连接集群。指定 `development.browser_executable` 或先执行 `make browser-install`。
3. 执行 `make test`、`make test-api`、`make test-worker-integration`、`make test-ui`。解释测试边界见[测试说明](#测试与验收)，不能把夹具测试表述为真实模型验收。
4. 要发布只涉及前端的修改，按通用流程执行 `make build COMPONENT=frontend`、`make publish COMPONENT=frontend`、`make deploy`。其余组件使用与当前源码指纹匹配的有效发布记录。首次部署构建全部组件。

Vite 构建产物在 `frontend/dist/`，不入库。没有 Git 的工作区也能完整构建、同步和验收；脚本不自动初始化、提交或推送代码。

## 同步完整工作区

在获得目标环境授权后填写 `sync.host` 和 `sync.directory`。远程目录使用 `~/workspace/guance-demo-t2i`，所有构建、测试和部署仍从该目录执行相同 Make 入口。

1. 明确本地源码目录、待验证的完整工作区和远程目标。先执行 `make snapshot` 生成 `.runtime/state/source-manifest.json`；清单按内容摘要和权限记录未提交文件及新增文件，不依赖 Git。
2. 核验远程目录实际归属。首次已有同名目录时需获得复用授权，发现未保全源码差异先另存可恢复副本、比较和合并。不要用建立新基线掩盖未处理的修改。
3. 执行 `make sync`。脚本显示实际源和目标，传输清单包含的全部源码。远程为空可首次同步；非空远程须与此前 `.runtime/state/synced-source.json` 或经核验的 `.runtime/state/source-manifest.json` 一致，否则拒绝覆盖。升级时可只读识别旧根目录的基线；后续基线写入 state/，旧文件不改写。
4. 同步在远程 `.runtime/cache/incoming-*` 校验传输内容，再核对目标没有新变化；把将替换的源码另存 `.runtime/backups/sync/` 并验证可读回，最后复制新文件并仅删除清单范围内已移除的旧源码。完成后逐文件验证摘要及权限。
5. `deploy/*.local.json`、`.local/`、`.env*`、`.runtime/`、模型、运行数据、Git 元数据（包括 worktree 的 .git 文件）、依赖缓存和 dist 均排除。目标机器独立准备配置与凭据；模型或 wheel 转运是单独的显式动作。普通同步不删除这些保留项。
6. 同步失败会返回非零。若已开始替换，按报错中的恢复目录核对清单并恢复旧源码，再处理差异；不要继续部署来源不明的混合工作区。源码不支持符号链接，以防路径越出工作区。

同步脚本不自动连接或测试其他环境。其本地测试覆盖清单、漂移拒绝、备份校验及运行数据保留；实际 SSH 目标仍须在授权环境执行验收。

## 依赖维护

前端直接依赖和开发依赖固定版本，`frontend/package-lock.json` 锁定传递依赖；浏览器工具使用根目录 lock。修改依赖时同时更新对应 lock，再执行统一测试和构建。Go 使用 go.mod/go.sum，当前工具链和构建镜像锁定 Go 1.27.4；升级时同时核对 deploy/images.lock.json 的版本/摘要，并运行 make test 与 make build COMPONENT=api。基础镜像由 `deploy/images.lock.json` 维护摘要，环境镜像源可在配置中显式覆盖。

Python worker 不是独立包。直接依赖位于 `worker/requirements.in`，Linux x86_64 / CPython 3.11 wheel 的版本与 SHA-256 位于 `worker/requirements.lock`。

- 正常安装使用已有 lock，构建中执行 `pip --require-hashes`。
- `make worker-wheels` 使用配置的 Python 基础镜像，在干净目录按已有 lock 下载 wheel，成功后替换项目管理的 `.runtime/cache/resolved-wheels/`。结合 `build.offline_wheels=true` 可离线构建 worker；不会更改 lock。
- 有意升级时编辑 `requirements.in`，执行 `make update-worker-lock`。此目标在同一目标平台重新解析下载、生成 lock，wheel 留在 `.runtime/runs/dependency-update-*`。审核 lock 的版本与摘要变化，再执行测试、构建、真实模型验收；不自动发布。
- 操作脚本的 PyYAML 依赖独立锁在 `scripts/requirements.lock`，`make setup` 安装，无需在开发机安装 torch。

调整依赖源不能修改产品功能，也不能跳过完整性校验。依赖升级解析可能产生不同于旧 lock 的传递版本，须按实际差异评审。

## 维护部署模板

在 `deploy/k8s/` 中修改 Kubernetes 资源的 Jinja2 模板。运行时参数在部署配置中维护。

### 模板位置

| 内容 | 唯一声明位置 |
| --- | --- |
| API、OTel 环境变量、业务 Secret 引用、安全配置、探针、数据卷/PVC、API Service | `deploy/k8s/base/api.yaml` |
| Profile 服务、Perfetto、Profile PVC 及独立端口 | `deploy/k8s/base/profile.yaml` |
| 固定只读凭据 Secret | `deploy/k8s/operations/secret.yaml` |
| Redis 参数、资源限制、数据卷/PVC、Service | `deploy/k8s/base/redis.yaml` |
| 两组 worker 的环境变量、执行组映射、资源限制、探针、安全配置、模型 PVC/挂载 | `deploy/k8s/base/workers.yaml` |
| 前端环境、资源限制、安全配置、公开配置挂载、NodePort/ClusterIP 条件 | `deploy/k8s/base/frontend.yaml` |
| namespace、项目标签、业务 ConfigMap、RUM ConfigMap、镜像替换规则、Resource 名称 replacements | `deploy/k8s/kustomization.yaml` |
| 模型校验/导入临时 Pod 的全部声明及只读/可写条件 | `deploy/k8s/operations/model-check.yaml` |
| Namespace、本项目管理的 Secret、凭据版本注解结构 | `deploy/k8s/operations/namespace.yaml`、`secret.yaml`、`secret-version.yaml` |

部署配置提供按环境变化的业务参数、资源预算和目标信息；模板清楚声明每个参数消费的位置。固定地址、端口、模型路径以及安全默认值直接放在模板。OTel 环境参数从 deploy/config.local.json 映射，模板声明 Downward API 和容器 env 顺序。

### 渲染与发布

这些 `.yaml` 文件包含 Jinja2 表达式和条件，不是可以直接提交给 Kubernetes 的最终清单。操作依赖通过 `scripts/requirements.lock` 锁定 Jinja2、MarkupSafe 与 PyYAML 的版本和 wheel 哈希，统一由 `make setup` 安装。

1. 修改相应模板，必要时修改所选 `CONFIG` 的参数值。
2. 执行 `make render-example` 检查通用示例，或 `make render CONFIG=<目标配置>` 检查实际目标。输出在该次 `.runtime/runs/.../rendered/deployment.yaml`。
3. 执行 `make test`，检查条件分支、环境变量顺序、Secret 引用及相关业务契约。
4. 获得目标环境授权后按标准流程同步并执行 `make deploy`。单独修改部署模板无需重建应用镜像；构建输入变更仍需 build/publish。
5. 按原 Make 验收入口核对实际运行，不把离线渲染通过当成部署或业务验收。

生成清单时，Jinja2 使用明确的配置/镜像/发布记录展开模板，然后 Kustomize 生成 ConfigMap 哈希名称、更新引用并合并资源。Python 只执行这个过程，不添加另一组参数映射或补丁。

API 的 Deployment 和容器名称由顶层 `replacements` 读取实际资源字段，写入基础模板的 `K8S_DEPLOYMENT_NAME`、`K8S_CONTAINER_NAME`，再供 `OTEL_RESOURCE_ATTRIBUTES` 引用，无需另设名称配置。`namePrefix`、`nameSuffix` 和容器改名补丁应在该顶层声明，保证替换读取最终名称。当前 API 仅一个容器，源和目标均使用 `containers.0`；如果未来调整容器结构，应同时检查这个定位。`make test` 调用实际渲染流程，覆盖默认名称、前缀、后缀、两者组合及容器改名后的属性与声明顺序。参见 [Kubernetes replacements 示例](https://kubernetes.io/docs/tasks/manage-kubernetes-objects/kustomization/#composing-and-customizing-resources)。

模板采用 StrictUndefined；缺少输入立即失败，不静默生成空值。动态值使用 `tojson` 输出 YAML 兼容的安全标量或对象，字符串环境变量需先转换成字符串再输出。不要将配置值当作 Jinja 模板再次执行。Kubernetes 的 `$(VAR)` 展开保持原样，引用的变量必须声明在使用者之前。

### Secret 与操作资源

模型校验 Pod 只在相应操作时从独立模板生成，不加入常驻部署。Python 保留已有的权限归属检查、模型校验/导入动作、创建等待及 finally 清理。Secret UID/resourceVersion 来自实际集群，作为运行时数据填入注解模板；并发轮换检查和协调停止仍由操作流程执行。

参考：[Jinja API 与 StrictUndefined](https://jinja.palletsprojects.com/en/stable/api/)。模板是可信的仓库代码；本实现不提供执行外部不可信模板的入口。

环境相关 OTel 选项和凭据流向见[配置参考](deployment-configuration-and-operations.md#部署参数)和[部署指南](deployment-configuration-and-operations.md#首次部署)。

## 测试与验收

测试命令从仓库根目录执行。按[首次部署](deployment-configuration-and-operations.md#首次部署)准备工具；需要目标配置的入口先执行 `make init` 并填写配置。测试不自动连接远程集群，部署验收则使用配置中的显式 context 和地址。

| 入口 | 验证范围 | 前置条件与证据 |
| --- | --- | --- |
| `make test-rum` | 前端 RUM 故障隔离、用户/Session 边界、同源追踪范围、公开配置投影和 Vue 构建 | Python、Node/npm、kubectl；不连接集群或采集后端。 |
| `make verify MODE=rum` | 已发布前端正常上报、关闭、初始化失败、上报失败四种状态下的真实模型完整业务；SDK 回调、事件、重放隐私、W3C 请求头及网关响应分别记录 | 已授权部署及真实 RUM 网关；[详细边界](deployment-configuration-and-operations.md#前端-rum-配置)。采集端实际接收需另外查询，浏览器通过不表示入库通过。 |
| `make test` | Go race 测试：认证、任务生命周期、清理分页、退避、回收失败不遮挡旧历史、上传、可信代理；操作脚本配置传递、Secret 版本更新和认证检查编排、验收预算/失败证据、任务与集群绑定、PNG/HTTP 校验在 Python 优化模式下有效、HTTPS 地址约束、待发布/部署/运行镜像一致性及验收期间变化拒绝、快速完成任务、目标选择、同步漂移/备份/数据保留；worker 超时、租约失效、停止和失败恢复单元测试；Vue 生产构建 | Go、Python、npm、kubectl；终端输出。不会读取用户环境中的 REDIS_TEST_URL。Linux 父死亡测试在其他系统跳过；真实 Redis worker 集成测试在此入口跳过。 |
| `make test-api` | 构建当前 Go API，使用独立真实 Redis，验证登录、活动任务删除拒绝、批量删除、过期上传、Redis 中断与恢复、真实 API 重启后新凭据生效及旧凭据/旧 worker token 拒绝、明确未执行的失败提交不落库、任务在错误 Redis 目标中不存在时拒绝验收绑定、HTTP 已隐藏但文件回收失败的识别及实际退避重试 | 本地 Docker Unix socket；临时密码与 token；`.runtime/runs/<test-api 运行编号>/result.json`。不访问集群、不复用现有 Redis，结束删除本次容器及卷。 |
| `make test-worker-integration` | 全部 worker 单元测试、Linux 父进程死亡约束，以及真实 Redis pending 恢复、ACK 失败、暂停故障、硬超时、队列隔离和 pending 迁移；要求没有跳过项 | 本地 Docker Unix socket；自动创建专属 Linux Python 容器、空 Redis 与独立内部网络，不发布端口。从 worker 锁中安装客户端与 OTel 依赖，使用可控的本地 OTLP 接收端；记录 Docker 原生架构和镜像 ID。证据 `.runtime/runs/<test-worker-integration 运行编号>/`；无论成功失败均清理本次容器、卷、网络和临时镜像。 |
| `make test-ui` | 通过真实浏览器操作 Vue：登录、Cookie 恢复、提交、刷新后选择本次任务（注入其他会话的更新记录）、详情/图片/下载身份核对、轮询 503 后恢复并清除查询错误、256×256 PNG 显示与下载、历史删除、逐项批量失败反馈、成功提交/批量删除后的历史 503 不覆盖主操作结果、手机布局、退出；生产 Nginx 同源代理和路由边界 | 本地 Docker、Go、Chrome/Chromium；构建真正 frontend Dockerfile，启动独立 API/Redis。测试镜像使用配置中固定的基础镜像及构建参数，在独立临时标签下构建，不推送镜像。推理使用测试 PNG 夹具，**不代表模型推理验收**。证据在 `.runtime/runs/<test-ui 运行编号>/`，结束清理本次容器、网络和唯一测试镜像标签。 |
| `make verify` | 部署环境中真实登录、实际模型任务、PNG CRC/尺寸/数据、历史记录、删除、Redis 清理状态及实际任务目录消失 | 已授权部署及可访问 frontend；从已有 Secret 读取凭据。汇总目录的 `run.json` 列出已验证的执行组和每个任务的子记录，`acceptance.json` 位于对应任务的目录。 |
| `make verify MODE=profile` | 工作台选择、独立联动、文件与元数据、真实 Perfetto SQL、任务删除及物理回收 | 已授权部署、可访问的两个 origin、浏览器与项目 Secret；结果在本次 run.json 和 browser.json。 |
| `make verify MODE=browser` | 部署环境中真实页面与模型生成链路、任务身份与集群绑定、Redis 状态及文件回收；另有受控批量失败响应检查 | 已授权部署和浏览器；同一 Secret；终端输出和 `.runtime/runs/<验收编号>/browser.json`。批量失败响应是浏览器夹具测试，不把它记为服务端故障实测。 |
| `make render` / `make snapshot` | 生成真实 Kubernetes 清单／记录完整源码摘要 | 离线检查；不能代替部署、网络、卷权限或模型验收。 |

### 浏览器与推理夹具

`test-ui` 的 API 是当前源码交叉编译的 Linux amd64 静态二进制，在临时只读、UID 65532 容器中运行；前端使用生产镜像与 CPU/内存限制。测试夹具通过共享 Lua 状态机领取任务，走真实内部上传接口及完成转换，浏览器经真实 API 消费结果。它不启动扩散模型 worker，也不验证 Kubernetes 调度或存储驱动。

`make test-ui` 还以受控响应验证工作台连续提交的采集选择、分析页按操作重试、页面返回、刷新恢复、新标签页打开干净地址，以及解析中等待和慢加载重试。内嵌接收器模拟握手与时间线出现。部署后的 `make verify MODE=profile` 使用真实文件验证时间线自动显示、清除资源 Cookie 后刷新恢复及 Perfetto SQL 解析。

`test-ui` 额外运行 RUM 启用、关闭、初始化失败和上报失败四个场景，每个场景均执行上述浏览器业务。使用测试专用公开配置；全部外部 RUM 上报被拦截，实际重放段在内存解压进行隐私检查，结果分别保存在 enabled/disabled/init-failure/report-failure.json。

浏览器可用 `make browser-install` 安装锁定 Playwright 对应的 Chromium，也可在配置中明确指定已安装 Chrome。使用系统 Chrome 的结果仅代表该版本；不等于验证全部浏览器。

开发或依赖变更涉及 worker 时，执行 `make test-worker-integration` 覆盖隔离 Redis 与真实子进程场景，并在获授权的部署环境另做真实模型验收。测试拒绝远程 Docker 端点、启动时核验新 Redis 为空，不读取用户设置的 REDIS_TEST_URL，不会对已有 Redis 执行清库测试。构建通过、Pod Running、页面打开均不是完整业务验收。

失败时检查相应 `.runtime` 记录；清理失败会单独报告剩余资源。测试产物和临时凭据不纳入源码同步或 Git。已有部署的模型和历史数据不能作为临时测试清理对象。

### 任务归属与数据回收

`make verify` 和 `make verify MODE=browser` 先从目标 Redis 核验本次任务身份及终态，并保存 binding.json；不存在或字段不匹配立即失败。真实模型验收允许首次查询即成功；运行中拒绝删除由 test-api 在受控执行状态下验证，避免观察与删除之间的竞态。没有匹配本次运行的删除前证据，不能以“Redis/目录中均不存在”作为回收成功。两条路径将接口可见性检查与文件回收分开记录：`scripts/acceptance.py` 的 404 只证明任务已隐藏，`file_cleanup_verified` 保持 false；Make 验收随后轮询 Redis Hash/索引和 API 挂载目录，只有持久化清理与物理目录消失同时满足才置 true。轮询期限 90 秒，单次远程探测超时 10 秒；权限、连接、校验异常或持续回收失败都会使验收失败，并保留任务 ID 与检查结果。历史仅检查 HTTP 的记录不能追溯地升级为文件回收证明。

`make test-api` 使用临时图片根目录的 ENOTDIR 故障验证上述区别：先确认删除接口返回 404，但清理意图与 PNG 仍保留；恢复目录后等待真实的 30 秒退避重试，再验证 Redis 状态及文件消失。该测试不需要模型，并且在 root 身份下也能可靠制造同类失败。

验收等待预算通过统一配置推导并由 Make 传入，两条验收路径都区分任务失败与等待到期。单元测试使用受控时钟验证超过十分钟后仍在合法预算内的任务，以及超时时任务 ID 和失败分类的持久化；浏览器本地 PNG 夹具使用显式 30 秒预算，不代替长时间真实模型测试。

凭据测试分两层：操作脚本测试核对 Secret 版本变化时的停止顺序、模板注解、未变更时的幂等行为和并发轮换拒绝；make test-api 在真实 API/Redis 中重启并更换凭据，运行部署所用的同一认证检查脚本。前者不代表实际 Kubernetes Secret 投射/Pod 更新已经验证，仍需在部署环境执行 make deploy 和真实业务验收。

### 验收记录与判定

每次 make test、test-api、test-worker-integration、test-ui、verify、test-browser 都建立独立 `.runtime/runs/<运行编号>/`，命令立即打印 run.json 路径。run.json 保存开始与结束时间、源码清单指纹、目标和总体状态；使用目标配置的入口还记录配置来源及摘要。测试或验收子进程的输出写入对应运行目录的 output.log。默认 HTTP 验收从汇总记录的 tasks[].record 定位各任务的日志和业务报告。依赖集群的验收还记录 Deployment 镜像引用和 Pod imageID，读取失败会明确记录失败阶段，不能把本地 release 摘要冒充实际部署镜像。make test 无需配置，其他上述入口要求现存 CONFIG 文件。

查看最新结果时先读 `.runtime/state/latest/` 中对应动作、目标和配置路径的索引，再打开其指向的 run.json；索引不复制 passed 等结论。失败或中断后的 running 记录不表示成功。单独的 result.json、acceptance.json 和 browser.json 属于子步骤，回收或外层操作失败可能发生在其之后。目录、备份保留和旧证据兼容规则见[工作目录生命周期](deployment-configuration-and-operations.md#工作目录与运行记录)。

HTTP 核心验收使用显式异常校验，不依赖 Python assert。回归测试在 PYTHONOPTIMIZE=1 和 2 的真实子进程中确认空图片、截断、CRC 错误、尾部数据及异常 HTTP 状态仍被拒绝。PNG 校验面向当前模型的 256×256、8 位 RGB/RGBA、非交错输出，并限制解压大小、检查扫描行；它不是通用 PNG 格式支持声明。

本地目标绑定集成检查使用两个独立 Redis 数据库模拟环境 A/B，执行生产的只读 Lua 探测；Kubernetes 传输由本地适配替代，因此不代表真实 pods/exec 或集群网络已验证。浏览器夹具额外验证其他任务成功不能掩盖本次任务失败。真实部署入口不会启用该夹具豁免。

## 发布验收

1. 核对变更涉及的业务契约。任务操作重点检查身份与归属、提交、状态恢复、删除和回收。发布流程核对源码、镜像摘要与实际运行容器的对应关系。
2. 执行 `make test`。API、前端和 Worker 集成变更分别使用 `make test-api`、`make test-ui`、`make test-worker-integration`。Worker 集成测试要求用例非零、无跳过，并以成功状态结束。
3. 执行 `make snapshot` 记录候选源码。已有测试记录应与候选源码对应，源码变更后重新验证受影响部分。
4. 在已授权环境执行 `make verify` 和 `make verify MODE=browser`。验收会核对 API、Profile、两组 Worker 和前端的发布摘要、Deployment、Pod、容器就绪状态和 imageID。结束时再次检查源码、配置、Deployment generation、容器身份及重启次数。验收期间须保持候选版本与部署稳定。
5. 核对任务结果、数据回收和最终运行记录。交付说明区分本地回归与真实部署验收，注明尚未验证的环境和功能。

镜像摘要用于固定内容身份，参见 [Kubernetes 镜像文档](https://kubernetes.io/docs/concepts/containers/images/)。当前运行身份检查接受发布摘要或发布时验证过的 config ID（包括带运行时前缀的形式）；如果运行时返回独立的平台 manifest 摘要且不能与发布记录中的身份对应，会明确拒绝验收，不猜测等价关系。需先取得该平台摘要与发布产物的可验证关联再扩展支持。

Python 优化会移除 assert，参见 [Python 语句规范](https://docs.python.org/3/reference/simple_stmts.html#the-assert-statement)。操作脚本的关键成功条件使用显式异常；api_faults 的测试断言保留，但启动时明确拒绝优化模式。回归覆盖优化级别 0、1、2 下失败退出、跳过、空结果及错误 HTTP 状态被拒绝。

### 可观测数据验收

RUM 归因、OTLP 接收与 Profile 文件各有独立的验收依据。测试程序和接收端核对方法见[观测数据验收](inference-service-observability.md#观测数据验收)。
