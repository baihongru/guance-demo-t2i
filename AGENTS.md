## 开发规范

继承全局规范。

## OTel 集成规范

- 优先采用 OpenTelemetry（OTel）官方 API、SDK、自动埋点和语义约定；使用与项目语言及框架兼容的官方发行版或维护良好的 instrumentation，不自行发明遥测协议、字段命名或上下文传播机制。
- 业务库只依赖 OTel API 并提供可选埋点，不自行初始化全局 SDK、选择后端或强制配置导出器；由应用启动层统一装配 Resource、Sampler、Propagator、Processor、Reader 和 Exporter，且确保初始化只执行一次。
- 在适用时优先启用框架或客户端的自动埋点；仅在缺少业务语义时补充手动埋点。避免同一操作重复生成等价 Span、指标或日志；Instrumentation Scope 应能标识埋点来源及版本。
- 遵循 OTel Semantic Conventions。Resource 描述服务、部署和运行实例等稳定身份信息（例如 `service.name`、`service.version`、`deployment.environment.name`）；不要把请求级、用户级或高基数字段放入 Resource。遵循项目约定为服务身份提供明确、稳定的值。
- Trace 应围绕有意义的操作建立父子关系，正确传递和结束 Span；使用标准属性和 Span Status 表达结果，将离散事件记为 Span Event。不要把正常业务分支标成错误，也不要记录无必要的高频、低价值 Span。
- 跨进程传播使用 OTel Propagator，默认遵循 W3C Trace Context；只有确有业务需要时才传播 Baggage。Baggage 会跨服务边界传播，不得放入凭据、个人信息或其他敏感数据，并应限制其字段和大小。
- 指标应对应可解释的业务或运行问题，使用有界的维度集合；避免将用户 ID、请求 ID、原始 URL、异常消息等高基数值作为指标属性。延迟分布优先使用 Histogram，并结合查询和告警需求选择单位、边界及聚合方式。
- 日志与 Trace 通过标准上下文关联（例如 Trace ID、Span ID）；优先使用现有日志框架的 OTel 集成，避免重复采集或重复输出。日志和 Span 属性只记录排障所需信息，敏感字段须在采集前过滤或脱敏。
- 将 OTLP 作为通用导出协议，后端地址、认证、TLS、采样和导出参数通过部署配置提供；遵循 OTel SDK 支持的标准环境变量及配置语义，不硬编码环境地址、密钥或后端专属逻辑。需要集中处理、过滤或路由遥测数据时，可评估部署 OTel Collector；Collector 不应成为未经验证的必需依赖。
- 明确遥测是核心业务路径之外的附属能力：导出失败不得阻断请求或改变业务结果。使用有界的批处理、队列和超时，避免无限缓存；可观测导出故障，但不得通过遥测自身递归地产生大量错误遥测。
- 应用关闭时按生命周期有序停止采集并在有限超时内 Flush/Shutdown，释放 SDK 及导出器资源；验证正常关闭和导出故障时均能及时退出。
- 测试应验证关键 Span、属性、上下文传播和指标语义，并覆盖 OTel 未启用或导出器不可用时的业务行为。避免依赖真实遥测后端的脆弱测试；需要测试导出时使用内存或可控的测试 Exporter。
- 以所用 OTel SDK 版本的官方文档和规范为准；升级 SDK、语义约定或自动埋点时，检查属性迁移、数据兼容性、采样行为及资源开销。

参考：
- [OpenTelemetry 文档](https://opentelemetry.io/docs/)
- [Instrumentation 概念](https://opentelemetry.io/docs/concepts/instrumentation/)
- [Semantic Conventions](https://opentelemetry.io/docs/specs/semconv/)
- [SDK 环境变量配置规范](https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/)