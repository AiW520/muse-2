# Muse 项目迭代升级交付报告

2026-12-13 · 方案 B · `codex/muse-gradual-upgrade` · 基线 `7719c86`

**隔离发布验收通过。切流前仍需验证真实上游及所用的 OSS 配置。** 本批交付 R1 主链路与 R2–R4 部分改进。保持 FastAPI 单实例、原生管理台、SQLite 和 PostgreSQL 双库架构。本批以独立分支交付，未变更生产部署。

## 交付变化

| 范围 | 实现及行为 | 主要证据 |
| --- | --- | --- |
| 任务与媒体 | 新图片和视频任务按调用方隔离。历史任务沿用旧规则。开启媒体鉴权时按归属校验新本地文件及引用，管理员保留访问能力。关闭时仍允许公开链接。OSS 直链策略不变。 | `app/request_context.py`、`app/media_access.py`、`app/routers/v1.py` |
| 异步受理 | 创建任务时用同一事务写调用日志和适用的预占。终态只处理一次，画廊及记录按任务批量取数。图片幂等摘要覆盖格式和超时，旧摘要只校验可还原的字段。 | `app/task_repository.py`、`app/call_log.py`、`app/muse_engine/service.py` |
| 成功计次 | 数据库用户 Key 的异步图片、视频、流式对话可选原子预占。按受理日结算，明确失败释放。结果未知仍占用额度。管理台支持凭依据核实、记录审计、拒绝重复处理。同步请求继续原口径。 | `app/api_keys.py`、`app/usage.py`、`app/routers/settings.py`、[计次方案](USAGE_ACCOUNTING.md) |
| 失败恢复 | 当日志连续写入失败，媒体任务可单独结束轮询并保留待核实用量。流式结束写失败时单独标记待核实，向仍连接的客户端传递错误。已结算或已释放的记录不会被迟到回调重开。 | `tests/test_api_keys_integration.py` 中的 `test_media_log_retry_failure_keeps_usage_unknown`、`test_unstarted_stream_release_write_failure_still_ends_sse`、`test_stream_log_failure_rolls_back_charge_and_allows_one_resolution` |
| 账号维护 | 批量额度查询使用维护锁，正确保存额度结果，保留零额度。查询不支持、忙碌或临时失败不再误改账号有效状态。 | `app/jobs_keepalive.py`、`tests/test_authorized_accounts.py` |
| 管理体验 | 窄屏导航、表格、键盘焦点、Key 用量核实、空号池提示及引擎来源显示已调整。multipart 上传限制单文件及合计读取量。 | `static/app.js`、`static/app.css`、`app/routers/health.py`、`app/routers/overview.py` |
| 性能 | 总览与时间序列下推数据库聚合，校正时间桶。新增任务日志索引。减少单次请求中重复加载运行配置的次数，未引入跨请求配置缓存。 | `app/routers/overview.py`、`app/schema_version.py`、`app/muse_engine/service.py` |

## 数据兼容和上线顺序

1. SQLite 升至 schema 16，PostgreSQL 经 Alembic 004、005 升级。新建 `media_owners`、`usage_baselines` 和 `usage_reservations`。旧用户 Key 的累计、日计数和重置日期写入期初快照。新增 Key 从零开始。历史任务无预占，不追溯扣退，不推测缺失归属。
2. 使用副本排练停准入、排空、备份与恢复。核对期初值、媒体清单、Key 序列及历史轮询。禁止新旧实例同时写入。迁移脚本覆盖 SQLite 14、15、16 导入空 PostgreSQL 目标。
3. `SUCCESS_ACCOUNTING_ENABLED=false` 为默认设置。启用前先核实上游结果凭据、人工核实责任人及超时告警。关闭开关仍保留并检查存量预占。数据库持续不可写时，独立标记也可能失败，需恢复数据库并重启核查中断请求。避免自动重发。
4. 优先回切到关闭开关的兼容版本。需要降级时先核清新增流水，恢复配套数据库、媒体、配置及加密密钥快照。详见[部署与回滚手册](deployment.md)。

## 最终验收

| 检查 | 结果 |
| --- | --- |
| SQLite、PostgreSQL 15.15 与 Redis 8.10.3 | 完整套件 396 通过，7 项按方言跳过。SQLite 单库 249 通过，13 跳过。均有一条 Starlette 测试客户端弃用警告。 |
| 管理台 | Chrome 159 在 320、390、768、1440 px 各检查 8 页。32 次导航无错误、无页面横向溢出。四个视口均完成一次测试用量核实，复查数据库状态。 |
| 日志查询 | 10 万行 SQLite 样本中，总览中位数从 192.2 降至 66.1 ms，时间序列从 90.2 降至 7.8 ms。 |
| 网关 | 中间版本未达标。减少重复配置读取后，按 100、500、1,000 客户端交替测三轮，端到端 p95 中位数分别下降 6.0%、7.2%、8.1%。只覆盖默认策略及本地模拟上游。 |
| 工程检查 | Python 编译、3 个 JS 语法检查、pip check、Compose 配置与 Git 差异检查通过。Ruff 541 → 513，mypy 118 → 89，按文件与诊断内容比对未见新增，整体仍未通过。 |
| 镜像 | 从 Amazon ECR Public 获取 Docker 官方 Python 和 Redis 镜像，Linux ARM64 构建成功。镜像内 249 项通过、13 跳过。SQLite 备份恢复和 PostgreSQL 15.18 + Redis 7.4.12 两套 Compose 环境之间的恢复、用量核实与开关回切通过。 |

[验证报告与逐轮数据](VALIDATION_REPORT.md)列有历史失败、重测过程和适用范围。本次没有复测全项目覆盖率。

## 剩余范围与建议

- 发布前验证授权上游的正常完成和异常结果、真实 OSS 的可读性与到期删除。在目标平台上复核容量、配置及恢复时间。未操作生产库和真实服务。
- 历史任务和公开链接仍沿用已确认的访问规则。若需收紧，先清点老客户端和对象可追溯性，单独评估切换。
- 长期未结告警、输入总预算、跨浏览器操作、前端模块拆分及静态检查存量问题尚未全部完成。继续保持单实例，不自动重放中断任务。[路线图](ROADMAP.md)列出各项验收要求。
- [项目认知](PROJECT_CONTEXT.md)、[架构和数据流](ARCHITECTURE.md)、[阅读覆盖](CODEBASE_MAP.md)、[问题清单](AUDIT_REPORT.md)、[方案决策](DECISIONS.md)及[实施进度](PROGRESS.md)保留范围和证据。
