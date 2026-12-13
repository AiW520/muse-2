# 企业网关改造：实现与验收状态

更新：2026-12-09。本批已推进 PostgreSQL、Redis 容量租约、任务持久化与部署基础。**尚不是完整企业版，也没有开放多 Worker 或多租户。** 源码版本以本仓库的 Git 提交记录为准；验收边界以本文及对应测试报告为准。

同日新增 [8 → 20 → 50 分阶段扩容验收](concurrency-rollout-20261209.md)：数据库 Key 扣额移出 HTTP 事件循环，消除事务中嵌套取连接造成的 PostgreSQL 连接池耗尽；提供多档模拟负载和本机升档预检工具。真实服务仍受已授权可用账号数限制，模拟结果不自动升级实际配置，不构成生产上线批准。

## 已可用

| 模块 | 已实现 | 边界 |
| --- | --- | --- |
| 授权账号 | Cookie 文本/JSON/文件导入、去重、更新、启停、分组/标签、检测；显式唤醒已有工作区并等待验证 | 检查 HTTP 会话 → 已就绪工作区 → Hatch Token → Noise → 订阅；保存不等于可用 |
| 代理 | HTTP/HTTPS/SOCKS5、认证、加密、检测、账号独立/批量绑定、修改后释放旧连接 | 故障暂停关联账号，不静默直连 |
| API Key | 创建、轮换、启停、删除、哈希验证、模型和调用次数限额 | 完整 Key 仅创建/轮换返回；多个 Key 仍共享账号池 |
| 调度 | 全局、每 Key、文本/图片/视频额度；单账号串行；有界队列；超时/取消；停机等待 | 同一对话模型的兼容别名共享额度；Key 级不等于用户级 |
| Redis | Lua 原子多维容量、账号生成/维护互斥、服务端时间、独立 token、续租/释放 | 不可用拒绝新任务；丢租停止调度，不自动重试；还不是持久化队列 |
| PostgreSQL | 连接池、Alembic、事务、关键行锁、跨进程实例锁及丢锁监控 | 继续强制单实例；不能保证网络分区时远端生成立即终止 |
| 任务 | 数据库持久化、唯一请求标识、原子更新、执行者 CAS 抢占、历史 JSON 导入 | 重启对未结束任务标失败并提示上游结果未知；不自动续跑 |
| 后台 | 账号、代理、分组、Key 及新增并发配置/协调状态 | 原生 JS 过渡页面，尚未迁 Vue |
| 部署 | Dockerfile、Compose、随机密钥初始化、健康检查、反向代理示例、迁移/备份文档 | 早期版本测试机部署通过；最新修复仅本地运行，镜像仓库与 SSH 超时，尚未更新远端 |

保留原 Muse 协议引擎，没有增加虚构模型。Token 单独导入和 confidential VM 明确不支持；纯协议额度查询返回 `protocol_quota_unsupported`。不会自动租工作区、绕过验证或通过换号重试规避 429。旧注册、卡池、自动补号默认禁用；PostgreSQL 模式禁止开启旧模块。

## 数据库设计与升级

SQLite schema 16；PostgreSQL Alembic `001_postgres_baseline` → `002_durable_tasks` → `003_object_storage` → `004_media_owners` → `005_success_accounting`。保留原业务表名称，未为了贴近参考项目而直接破坏已有接口。

| 表 | 当前用途 / 迁移 |
| --- | --- |
| `pool_accounts` | 账号、加密 Cookie/密码、proxy_id、授权状态/时间、凭证指纹/版本、工作区、标签；v12 历史账号重验、重复凭证停用 |
| `proxies` | 加密网络配置、启用、检测状态、延迟、版本；旧明文代理转换后清空 |
| `account_groups` / `account_group_members` | 管理分组、多对多外键；不是租户权限边界 |
| `api_keys` | Key 哈希、模型约束、日/总调用额度；PG 事务行锁防止超扣 |
| `tasks` | id、kind、status、创建/更新时间、owner_id、request_key/hash、worker_id、version、payload_json；请求标识唯一，状态/归属索引 |
| `media_owners` | 本地文件名和调用者标识，历史文件保留旧规则 |
| `usage_baselines` / `usage_reservations` | 迁移期初值及异步、流式请求的预占状态与受理日期 |
| `call_logs` / `audit_logs` | 调用和管理操作记录；不包含完整凭证 |
| `app_settings` | 配置及加密敏感设置；新增并发项旧库缺失时使用默认值 8 |
| `schema_migrations` / `meta` | 版本和一次性 JSON 导入标记；原文件保留，损坏则回滚并停止启动 |

`tasks.owner_id` 历史值为 `legacy-admin`，这批旧任务仍沿用兼容读取。新任务按 Key 隔离，新本地文件遵循媒体鉴权开关。新表可重复迁移；SQLite→PG 工具预检原密钥、空目标、任务历史，事务复制并核对行数及自增序列。`users`、独立 `account_credentials`、租户 `usage_logs/system_settings` 仍未落地。

**禁止新旧版本混跑和直接回滚二进制。** 回退必须使用对应源码及升级前数据库、环境密钥、媒体整体备份。任务执行输入仍在内存，任务表不等于可靠消息队列，尚未实现事务 outbox 与跨 Worker 计费/提交原子性。

## 验证

自动化测试使用临时 SQLite、真实 PostgreSQL/Redis 测试容器，以及离线协议/HTTP 模拟上游。后续已用用户明确授权的本地账号和真实数据库 API Key 验证：文本、SSE、文生图、图片编辑、文生视频和图生视频。实测发现并修复 UNKNOWN 误判及历史媒体串结果；图生视频首次网络超时，单独复测通过。图片尺寸与文生视频时长未精确遵循请求，不承诺完全参数兼容。详见 [真实验收记录](live-acceptance-20261209.md)。真实并发和长期稳定性未验证。

覆盖：凭证导入/加密/脱敏、无效授权、代理与会话隔离、HTTP/WebSocket 代理路径、Key 配额、三类 API、SSE、限流不换号、调度限制、取消超时、优雅关闭、六个进程抢占同一任务、Redis 多进程容量和租约失效、数据库锁丢失停止服务、迁移与历史数据、实际服务进程重启后的 Key 和任务恢复。

运行命令、环境与部署验证限制见 [部署文档](deployment.md)。最新本机回归（含分阶段并发与真实 PG/Redis）：257 项通过、5 项按数据库类型跳过、1 项 TestClient 依赖弃用提示；本地服务重启后真实 Key 持久化通过。早期远端镜像回归为 181 项通过、4 项跳过，不能作为最新版本部署验收；完整验收之前不将此版本描述为生产级多租户网关。

100/500/1000 客户端报告见 [原始 JSON](benchmark-20261209.json)。使用 16 个模拟账号和 16 个执行槽，本地 HTTP 模拟每次等待 50ms，PG + Redis。三档错误率 0，吞吐约 91–102 请求/秒。此处为早期报告；新增数据库 API Key 的 8/20/50 档 13 组验收、50 槽连续 3000 请求及实际吞吐见 [分阶段报告](concurrency-rollout-20261209.md)，两轮模拟配置不同，不能直接对比。这是同机短时突发的 ASGI 测试，客户端、网关、模拟上游共用进程资源；不是网络入口压测、长期稳定性测试或真实 Muse 容量。排队时间从调度提交计起，不含鉴权和数据库受理耗时。

测试机已部署至 `192.168.50.207:18093`，见 [部署验收记录](test-deployment-20261209.md)。测试期间 PostgreSQL 曾发生内部进程异常并自动恢复，网关因失去数据库锁停止受理；重启网关恢复，异常根因未定位，仍为上线阻塞项。

本机 8090 已启动；后台新增四项并发配置及状态显示通过浏览器检查，无控制台错误。SQLite v13 升级前备份：`data/backups/20261209T041435509424Z`；更早 v12 前备份仍保留。没有把本机用户数据库静默切换为 PostgreSQL。

## 待完成

1. 用户/租户归属、账号/Key/任务/媒体权限隔离、真正用户级聚合限额。
2. 持久化执行输入、outbox、任务租约与计费一致性、恢复执行、多 Worker；必须完成故障测试后才能解除实例锁。
3. 全链路异步数据库与请求受理；目前部分同步访问仍会阻塞事件循环。Redis 心跳使用线程，规模扩大后需集中续租。
4. Vue 3、主题、完整 16 个后台页面和更细的用量统计。
5. 生产备份恢复演练、长时压力及网络分区故障验证；测试机容器构建、启动和网关重建已通过。
6. 外部参考素材 URL 在入队前由原安全下载器下载，尚未按最终账号代理隔离；协议上传和结果读取走账号连接。
7. 批量授权检测仍非持久化后台任务；无法通过重启恢复未完成导入。
8. 本地单个授权账号已完成文本、图片和视频的少量 API Key 实测；其他账号、额度查询、真实并发、精确尺寸/时长及长时稳定性仍待验证。
9. 两项目全仓逐文件审计尚未完成；已重点核对核心协议、账号、代理、Key、调度和持久化相关源码。

已有工作区恢复的接口、限制与实测记录见 [workspace-recovery.md](workspace-recovery.md)。

完整文件清单见 [changed-files.txt](changed-files.txt)。

## 修改范围

- 认证/账号/网络：`app/{account_security,account_management,credentials,proxies,security,upstream_errors}.py`、账号/网络路由、协议网络配置、账号池。
- 数据：`app/{db,postgres,database_migration,migrations,task_repository,runtime_settings,api_keys}.py`、`alembic.ini`、`migrations/`。
- 调度/API：`app/{redis_limits,request_context,instance_lock,auth_api,main,config}.py`、`app/muse_engine/{service,scheduler,tasks}.py`、v1/健康/设置路由。
- 后台：`static/{index.html,app.js,network.js}`。
- 运维：`Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.env.example`、`deploy/`、`scripts/{backup_local,init_deployment,migrate_postgres,benchmark_gateway,run_local}.*`。
- 测试：`tests/test_{authorized_accounts,auth_transport,enterprise_migrations,api_keys_integration,generation_integration,generation_scheduler,instance_lock,durable_storage,redis_limits,readiness,deployment}.py`。
- 文档：README、本目录、API Key 和并发说明。

## 阿里云 OSS 媒体存储

新增公开直链、加密配置、12 小时到期台账、后台删除重试和重启补清理。真实云端验收需在后台提供 OSS 配置，默认关闭。说明与边界见 [对象存储](object-storage.md)。
