# 系统架构与任务接口

## 组件与任务生命周期

Vue 3 前端独立构建和部署，由 Nginx 提供静态资源并把 `/api/` 同源代理到 Go API。Go API 提供业务接口。`/internal/` 仅供内部 worker 访问，前端入口返回 404。开发时由 Vite 提供同样的 `/api/` 代理。

浏览器通过同源 API 登录和管理任务。API 使用 Redis 保存会话、任务和索引，并通过共享 Lua 状态机原子地创建任务与写入 Streams。执行组轮询分配，每个 worker 串行执行任务；每个任务在独立 spawn 进程中加载模型并执行 Pipeline，完成后释放进程及模型内存。

Pipeline 的具名步骤为 preprocess、inference、encode、save。模型和上传客户端独立，步骤失败即中断。父进程负责租约、进度、业务用时、持久化终态和确认消息；子进程执行推理、报告进度与结果。勾选 Profile 的任务复用推理进程采集；父进程提交业务终态和导出状态后，通过管道放行子进程导出和上传。Worker 收到 SIGTERM 或 SIGINT 后撤销就绪状态，停止领取新任务，允许已领取的任务在排空期限内完成。执行超时、租约失效或排空期限届满时，父进程终止推理子进程，必要时发送 SIGKILL 并回收。Linux 子进程绑定父进程死亡信号。每任务加载模型会增加延迟，但提供明确的资源释放边界。

任务处于 queued 或 running 时保留队列消息。任务进入终态、进入删除流程或记录已清理后，确认脚本可执行 XACK 和 XDEL。缺少合法任务 ID 的消息由 Worker 将原消息 ID 和拒绝原因写入死信流，再确认并移除原消息。领取、心跳、完成和图片上传遵循执行归属与租约；Profile 上传在业务终态后校验本次 Worker 归属和独立导出期限。worker 退出或消息确认失败后，pending 消息由 XAUTOCLAIM 恢复；已经运行且租约到期的任务标记失败，之后的任务继续执行，不重复执行旧推理。

图片先写 staging 并完整解析 PNG，校验固定尺寸和 8 MiB 上限，再在单 API 进程的任务锁内提交文件与 Redis 图片标记。任务删除原子地持久化意图、从可见历史索引移除并从到期索引移交清理队列，后台维护负责删文件、确认消息和清理索引。删除失败退避 30 秒；重复删除保留已有退避，不阻塞后续到期页。执行中任务拒绝手动删除，到期回收暂缓 30 秒。升级前已有的 deleting 记录在下次后台重试时先重放幂等删除意图、移出旧历史索引，再尝试物理清理；文件仍不可删也不会继续遮挡历史。

## HTTP 契约

| 方法与路径 | 用途 |
| --- | --- |
| POST /api/login | username/password 登录，HttpOnly、SameSite=Lax 会话 Cookie |
| POST /api/logout | 删除会话并清除 Cookie |
| GET /api/me | 恢复登录身份 |
| POST /api/tasks | `{ "prompt": "…" }` 创建任务；可选布尔字段 `profile` 请求采集。返回 202 和任务对象 |
| GET /api/tasks | 按时间倒序读取当前用户历史索引的前 100 项，返回其中仍可见的任务 |
| GET /api/tasks/{id} | 任务详情 |
| GET /api/tasks/{id}/image | 登录用户所属任务的 PNG |
| DELETE /api/tasks/{id} | 接受删除返回 202，执行中 409，不存在/无归属 404 |
| POST /api/tasks/delete | task_ids 数组，返回 accepted ID 列表与 failed 的 task_id/status |
| PUT /internal/tasks/{id}/image | Bearer worker token 和 X-Worker-ID，租约有效方可上传 |
| GET /healthz、/readyz | 进程健康、Redis 可用性 |

任务对象包含 task_id、prompt、status、stage、progress、group_id、created_ms，以及有值时的 started_ms、finished_ms、duration_seconds、error、image_url。采集任务额外返回 profile_status，详情在有值时包含 profile_error、profile_metadata。采集状态、文件读取与访问权限见 [Worker CPU Profile 与观测云联动](inference-service-observability.md#worker-cpu-profile-与观测云联动)。seed 由任务 ID 前八个十六进制字符确定。输出尺寸是固定业务规格。

当前已知消费者为本仓库页面和验收脚本；没有仓库外消费者清单。接口严格拒绝未知请求字段。到期时间以 Redis 到期索引为唯一来源，不在任务 Hash 重复存储。

资源归属由会话身份判定。非 GET/HEAD 请求校验存在的 Origin。登录每 IP 每分钟最多 20 次，默认每用户最多 8 个未完成任务。Redis 故障返回明确失败，未持久化的提交或删除不会伪造成功。

前端用会话代次和请求序号丢弃退出登录后或已过时的响应，任务轮询和历史刷新在卸载/退出时释放。批量删除按 accepted 与 failed 的任务 ID、状态逐项消费，不把部分失败当作全部成功。提交/轮询结果、删除结果和历史刷新错误独立保存：附属历史查询失败不覆盖已提交任务或逐项删除反馈；刷新恢复仅清除刷新错误。删除成功项立即移出当前列表。

生产 Nginx 覆盖 X-Forwarded-For。API 仅在直接连接方命中显式 TRUSTED_PROXY_CIDRS 时接受单个有效 IP，否则使用 TCP 对端地址进行登录限流。

## 队列键与提交重试

执行队列使用 `queue:tasks:<group>`，与 `tasks:active`、`tasks:expiry`、`tasks:cleanup` 及死信流 `tasks:dead` 分离。执行组名称在 API、worker 和配置入口统一限制为 1–63 个小写字母、数字或连字符，首尾必须为字母或数字；active、expiry、cleanup、dead 均可安全用于新队列。旧 `tasks:<group>` Stream 需要停写迁移，不能混跑旧、新队列版本，操作步骤见[旧队列迁移](deployment-configuration-and-operations.md#旧队列迁移)。

创建成功的响应直接使用共享 Lua 返回的执行组、消息 ID，以及本次生成的任务 ID、创建时间构造，不再执行附属 HGETALL。Redis 客户端对同一次创建调用的重试复用任务 ID，Lua 返回原有结果，不重复入队或占用配额。独立的 HTTP POST 仍创建独立任务，不提供跨请求幂等键；浏览器不会自动重发提交。若提交响应丢失或返回结果未确认，应先刷新历史核对，不能将 503 视为已经证明任务未入队。
