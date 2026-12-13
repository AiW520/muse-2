# 系统架构

## 当前部署

~~~mermaid
flowchart LR
  Admin["管理员浏览器"] --> UI["静态管理台"]
  UI --> Ops["/api 管理接口<br/>签名 Cookie"]
  UI --> Public["/v1 生成接口<br/>Bearer Key"]
  Client["中转站和 API 客户端"] --> Public
  Ops --> Core["账号 / 代理 / Key / 记录 / 存储配置"]
  Public --> API["鉴权、额度和输入准备"]
  API --> Q["单进程有界调度器"]
  Q --> Pool["账号池和账号独占"]
  Q -. "可选租约" .-> Redis["Redis"]
  Pool --> Noise["协议适配器和连接复用"]
  Pool -. "显式兼容配置" .-> CDP["Chromium/CDP"]
  Noise --> Muse["Muse HTTP / Noise WebSocket"]
  Q --> Media["本地结果和 OSS 转存"]
  Media --> OSS["阿里云 OSS"]
  Core --> DB["SQLite WAL / PostgreSQL"]
  API --> DB
  Q --> DB
  Media --> DB
~~~

`main.py` 在启动时取得 SQLite 文件锁或 PostgreSQL advisory lock，再迁移、初始化可选 Redis、恢复任务和启动后台线程。Redis 租约覆盖全局、Key、模型、账号。服务在 Redis 租约丢失时停止接单。Compose 默认 loopback、单实例、非 root、持久化卷和只读根文件系统。

## 业务状态和数据流

~~~mermaid
sequenceDiagram
  participant U as 客户端/管理台
  participant R as FastAPI
  participant D as 业务数据库
  participant S as 调度和账号池
  participant M as Muse
  participant O as 本地文件/OSS
  U->>R: Bearer + 生成请求
  R->>D: 验证调用身份
  R->>R: 校验模型及许可
  alt 开启成功计次且为异步媒体或流式对话
      R->>R: 校验输入及适用的幂等键
      R->>D: 同事务创建预占与调用日志，媒体同时写任务
  else 专用图片任务入口
      R->>R: 准备素材并检查幂等
      R->>D: 仅新任务预占数据库 Key 额度
  else 其他生成入口
      R->>D: 预占数据库 Key 额度
      R->>R: 解析业务参数和素材
  end
  opt 受理计次的异步媒体任务
      R->>D: 同事务创建任务与受理日志
  end
  R->>S: 提交有界队列
  opt 异步媒体任务已受理
      R-->>U: task_id 与当前状态
  end
  opt 异步媒体任务
      S->>D: CAS 抢占任务
  end
  S->>D: 选择可用账号
  S->>M: 更新会话并生成
  M-->>S: 文本片段或媒体结果
  opt 对话
      S-->>R: 文本片段或完整文本
      S->>D: 有预占时按生产端结果结算、释放或待核实
      R-->>U: SSE 或 JSON
  end
  opt 图片或视频
      S->>O: 保存本地文件并按配置上传
      S->>D: 登记媒体归属和对象台账
      S->>D: 同事务更新任务、调用记录及适用的用量预占
      U->>R: 轮询，或请求媒体
      R-->>U: 状态、文件或 OSS 链接
  end
~~~

- 对话在 `service.py::chat_completions` 聚合流式结果或返回 SSE。已开始的流遇错时保留客户端已收到的段落，避免自动跨号重发。SSE HTTP 状态、最终结果和用量要分别观察。
- 生图支持同步 URL 或 base64。异步创建后由 `claim_task` 将记录从 `queued` 改为 `processing`，worker 根据最终结果置 `completed` 或 `failed`。数据库记录任务，待执行参数仍留在进程内。启动恢复不确定任务时写入 `server_restarted`。
- 账号从待验证到已验证、可调度，或者进入失效、冷却、停用等状态。凭证版本及账号独占保护维修和生成的交叉路径。协议层从 HTTP 会话、工作区和连接授权进入 Noise 通道。默认拒绝不支持的工作区证明路径。
- OSS 记录按 `uploading → ready/upload_failed → deleting → deleted` 演进，使用对象所属配置版本删除。云端出错后按退避重试。旧未纳管本地文件保留历史行为。

## 配置、任务和错误处理

- 配置由环境和本地模板载入。运行时设置覆盖基础值。界面登录走签名会话，试调入口签发短时 Key，配置变更写入 `app_settings`。生产部署使用环境配置的持久密钥。
- 调度并发先取引擎和全局两者中的较小值，再受每把 Key、模型、账号和可用工作区约束。实际默认值为全局 8、引擎 2、队列 64、等待预算 25 秒。等待队列和可用账号共享预算。成功选中后直到上游工作真正退出才释放账号。移交存储期间仍占全局执行位。
- 数据库 Key 的日限制采用上海日期。模型查询、任务查询和下载不扣次数。`SUCCESS_ACCOUNTING_ENABLED=false` 时，异步受理及流开始是当前计量点。打开后，异步任务和 SSE 先写预占，明确成功才结算，失败释放，超时或重启未知时待核实。同步 4xx 退回预占，5xx 取决于配置。依据见 `app/auth_api.py`、`app/api_keys.py`、`app/usage.py` 和[接入规则](../api-keys.md)。
- 画廊聚合 `call_logs` 并按 `upstream_task_id` 读取任务。记录页另有状态分类。任务、调用日志与媒体对象分别表达执行状态、请求情况和交付期限，它们的状态变化时间不同，需共同展示。

## 关键数据关系

~~~mermaid
erDiagram
  PROXIES o|--o{ POOL_ACCOUNTS : FK
  POOL_ACCOUNTS ||--o{ ACCOUNT_GROUP_MEMBERS : FK
  ACCOUNT_GROUPS ||--o{ ACCOUNT_GROUP_MEMBERS : FK
  OBJECT_STORAGE_CONFIGS ||--o{ MEDIA_OBJECTS : FK
  API_KEYS o|..o{ CALL_LOGS : key_id
  API_KEYS o|..o| USAGE_BASELINES : key_id
  API_KEYS o|..o{ USAGE_RESERVATIONS : key_id
  TASKS o|..o| USAGE_RESERVATIONS : operation_id
  MEDIA_OWNERS o|..o| MEDIA_OBJECTS : filename
  TASKS o|..o{ CALL_LOGS : upstream_task_id
  MEDIA_OBJECTS o|..o{ TASKS : "result.filename"
~~~

虚线表示应用关联。`tasks.owner_id` 当前无 Key 外键，旧默认值为 `legacy-admin`。新任务按调用 Key 隔离，历史任务保留兼容读取。schema 16 新增 `media_owners`、`usage_reservations` 和 `usage_baselines`，历史媒体不强行回填。`call_logs` 记录状态、时间、Key 前缀、任务引用和诊断摘要。主数据另有 `pool_account_meta`、后台配置、保活记录、审计记录、迁移版本和旧模块表。DDL 依据为 `app/db.py`、`app/migrations.py`、`app/task_repository.py`、`app/schema_version.py`、`app/storage_schema.py`、`migrations/baseline_postgres.sql` 和 001–005 revisions。

## 目标架构草案

| 领域 | 当前 | 目标 |
| --- | --- | --- |
| API | 多路由各自解析、记账、查结果 | 单一认证和所有权策略，统一生成命令/返回 DTO、错误码及请求 ID。保留既有路径与客户端可依赖结构。 |
| 任务 | 进程内队列、DB 记录和 CAS | 先合并任务创建、幂等、用量和日志。若恢复队列获批准，再落库执行所需输入，区分未提交、结果确定及状态未知。 |
| 账号与协议 | Engine、池、协议和维护动作交叉引用 | 生成、验证、显式工作区维护均通过统一账号租约，协议和 CDP 由清楚的适配接口隔离。 |
| 媒体 | 结果对象与应用文件名关联，公开 OSS 直链 | 权限和交付统一入口、明确媒体生命周期与可观测性。链接模式按消费者契约审批。 |
| 管理台 | hash 页面共享全局状态、HTML 拼装 | 保留桌面和手机的统一组件与语义样式，按任务、控制台、运维功能拆模块，集中请求取消、错误和空状态。 |
| 数据 | 双数据库、迁移分散、日志全表聚合 | 迁移兼容矩阵、显式历史归属策略、按真实查询建索引和聚合、留存及恢复演练。 |
| 运行 | 单 worker、Redis 可选、健康和管理快照 | 保留单 worker，补事件指标、告警、备份演练和受控发布。队列恢复和多实例分别评估。 |

建议的拆分顺序为路由与 DTO → 应用服务 → SQL 仓储/外部适配器 → 测试与运维。架构决策与选择条件见[决策记录](DECISIONS.md)，分阶段验收见[路线图](ROADMAP.md)。
