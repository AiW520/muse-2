# 企业网关改造：审计与执行记录

> 2026-12-13 主线基线、当前问题与实施方案见 [项目深度理解报告](PROJECT_CONTEXT.md)、[审计报告](AUDIT_REPORT.md)和[升级路线图](ROADMAP.md)。本文保留此前的设计与交付历史。

日期：2026-12-09。基线 Muse2API main `4cbb627`，叠加本地单进程调度与 API Key 改动。

## 基线审计时核对的 Muse 调用链

- Cookie → `/api/session` 查询授权工作区 → `/api/hatch/token` → Noise XX WebSocket → 订阅 → chat.stream / 文件上传 / 媒体读取。
- Cookie 是 HTTP 会话凭证，不能单独证明 Noise 可用；还需要已分配的标准工作区、运行状态、连接 Token、Noise 握手及订阅成功。
- 原引擎明确不支持 confidential VM 的证明流程。不能通过切换浏览器、代理或账号绕过授权失败。
- 原导入只校验 hatch_sess 的存在，检测会自动租工作区，凭证更新后可能继续使用旧验证状态。
- 原账号代理配置内含明文密码，HTTP/Noise 部分使用同一代理，但检测、保活及全局代理回退策略不一致。
- 旧连接指纹只比较 Cookie 前 12 字符和代理密码是否存在，不能可靠识别凭证变更。
- 同步协议请求运行在线程/独立事件循环中。当前调度是单进程账号互斥，不是 Redis 分布式租约。
- 旧异常循环可能换号重试；上游 HTTP 429 没有保留 Retry-After。
- SQLite + JSON 任务文件；后台原生 JS；注册/卡池/补号仍耦合。

证据：app/muse_engine/{protocol_client,protocol_pool,service,engine}.py、app/pool/store.py、app/routers/accounts.py、app/db.py、app/main.py、tests/。

## 分阶段实施与验收

1. 认证审计：保留 Noise 协议，提供无生成、无租赁、无注册的授权探测；明确未支持的 VM/凭证类型。测试 HTTP/Noise 失败、授权门与关闭资源。
2. 授权账号：严格 Cookie/JSON 批量导入、去重、更新后重新验证、敏感字段不回显、分组/标签、版本迁移和审计记录；未验证账号不可调度。
3. 网络隔离：独立代理表与 proxy_id，迁移旧明文代理；账号操作与生成共用互斥锁；配置变更释放旧连接；网络失败不得直连降级。
4. 持久化和调度：PostgreSQL、Redis 租约/持久化队列、用户及模型并发、任务归属和跨 Worker 一致性。完成前继续强制单 Worker，不能只移除实例锁。
5. Vue 3 中文后台：逐页替换，保留已有可用管理入口；深浅主题、用户、分组、任务、画廊、用量和系统状态。
6. 部署与验收：Docker Compose、迁移/备份恢复、API 文档、100/500/1000 模拟客户端压力报告。真实上游验证需明确授权测试账号。

每阶段完成相关测试后推进下一阶段。数据库新字段必须有旧数据回填和失败回滚说明。禁止用模拟结果声称真实上游容量。

## 当前审计限制

Sub2API 已下载至 `/tmp/muse-enterprise-reference/sub2api`，锁定提交 `fa5fcab5f0e3f347aaed94ae038a2f7896b4932b`。已阅读相关架构源码，不代表完成两个项目全部源码的逐文件审计：

| 模块 | Sub2API 对照文件 | 本次采用或保留的约束 |
| --- | --- | --- |
| 账号、代理 | `backend/ent/schema/account.go`、`proxy.go` | 独立代理实体、账号外键，凭证加密；禁用任何自动直连回退 |
| 分组 | `backend/ent/schema/group.go`、`account_group.go` | 多对多关联；目前仅行政分组，不当作租户权限 |
| 用户、API Key | `backend/ent/schema/user.go`、`api_key.go` | 用户归属与授权边界待第四阶段落实，当前 Key 共用账号池 |
| 调度 | `backend/internal/repository/concurrency_cache.go`、`backend/internal/service/concurrency_service.go` | 采用 Redis 原子槽位、服务端时间、独立租约 ID/续约；持久化执行队列和多 Worker 仍待实现 |
| 部署与前端 | `deploy/docker-compose.yml`、`frontend/package.json`、迁移说明 | 已增加 PostgreSQL/Redis 后端和 Compose 配置；保留 SQLite 兼容，Vue 尚未实现 |

Muse 授权链、池、网络、持久化及接口相关文件已重点审查。注册、支付等旧模块仅做调用边界检查并默认关闭，没有完整业务审计。没有使用真实 Muse 账号执行验证或生成。

## 本批落地状态

- 已实现 Cookie/JSON 导入校验、凭证去重、HTTP + Noise + 订阅授权检查、失败拒绝调度、凭证更新后失效重验。
- 已实现账号分组、标签和单条/批量代理绑定；修改/删除/检测与生成共用账号互斥租约。
- 已实现独立代理管理、密码加密、连通性检测、失败暂停关联账号；HTTP、HTTPS、SOCKS5 本地模拟传输通过测试。
- 旧 Cookie 与密码密文兼容原密钥派生；旧代理明文转换加密；敏感系统设置加密；普通接口不返回完整凭证或旧 Key 显示缓存。
- 保留 Noise 协议。429 尊重 Retry-After，不自动换账号重试；默认关闭注册、卡池、补号路由与调度。
- 管理台增加代理、分组、批量网络配置及授权状态；仍为原生 JS 过渡界面。
- SQLite 版本 13、PostgreSQL Alembic 和任务导入包含迁移与回滚测试；实例锁在迁移前取得，多 Worker 仍被禁止。
- 新增 Redis 容量租约、Key/模型限制、数据库任务 CAS 抢占、真实服务进程重启和 100/500/1000 模拟压测；不等于可恢复分布式执行。

详情、可执行命令及验收范围见 [本批交付记录](./implementation-status.md)。第四及第六阶段已有部分实现，尚未全部完成；第五阶段尚未完成，也未完成第一阶段要求的全仓逐文件审计。不能按完整企业网关验收。
