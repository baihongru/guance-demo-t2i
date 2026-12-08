# 从图像生成到 CPU 算子分析

以“水彩小屋”的生成为例，工作台给出创作结果，观测云 RUM 记录用户提交后浏览器收到的响应，链路火焰图展示 Worker 的执行耗时。对开启 Profile 采集的任务，还可以从链路直接打开 Perfetto，查看某一轮推理执行了哪些 CPU 算子。

## 在工作台查看生成结果

用户选中“水彩小屋”预设，勾选“生成时采集 Profile”后提交任务。结果区显示一张 256 × 256 的图像，生成耗时为 39.091 秒。“已完成”表示图像可以下载，“Profile · 可分析”表示本次任务的性能文件已就绪。

![图像工作室中已完成的水彩小屋、生成耗时和 Profile 就绪状态](images/studio.png)

## 用 RUM 确认生成请求已受理

观测云的页面时间线依次记录了输入达到提交条件的 `prompt_ready`、点击“生成图片”和业务动作 `generation_requested`。随后，`/api/tasks` 请求在 24.30 毫秒内返回 HTTP 202，说明 API 已受理任务。后续轮询请求的路径中包含任务 ID，可用它在链路中找到这次生成。左侧会话重放保留了页面布局，并遮罩了输入内容。

![RUM 会话重放和事件时间线中的生成操作、HTTP 202 响应及任务轮询](images/rum.png)

## 在 Trace 中定位 Worker 的主要耗时

在链路火焰图中展开 `t2i-worker` 的 `task execute`，可以看到 38.16 秒的任务执行中，模型加载（`model load`）占 9.68 秒，模型推理（`pipeline inference`）占 28.35 秒。对这次生成，推理是用时最长的阶段。要进一步查看阶段内部的执行细节，可在 Span 的 `t2i_task_id` 字段菜单中选择“Profile 分析”，打开该任务的性能文件。

![Worker 链路火焰图中的模型加载与推理耗时，以及任务 ID 上的 Profile 分析入口](images/trace.png)

## 在 Profile 中查看推理算子

独立 Profile 服务在 Perfetto 中打开 CPU 时间线。右侧的任务 ID 与 RUM 轮询路径、链路的 `t2i_task_id` 一致；Trace ID 与火焰图顶部一致。Pipeline Span ID 则对应 `pipeline inference`，可在同一条链路中定位到这段推理。

这次任务运行了 12 轮去噪，Profile 记录了其中前两轮的算子细节。选中时间线中的 `aten::conv2d`，可以看到这一次卷积调用持续约 22.86 毫秒，以及它所在的 Python 线程。结合右侧的实际采集范围，可以区分哪些轮次有算子明细，哪些轮次需要回到 Trace 查看阶段耗时。

![Perfetto 中选中的卷积算子及其耗时，右侧展示关联标识和实际采集范围](images/profile.png)

埋点位置、跨进程上下文传播、Profile 采集边界和高级联动配置见[推理服务可观测性设计与实现](inference-service-observability.md)。
