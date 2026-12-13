# 审计与升级进度

| 阶段 | 状态 | 交付 |
| --- | --- | --- |
| 第一阶段，理解与基线 | 主线核心调用链已追踪。逐文件覆盖层级和剩余项有记录。 | [深度理解报告](PROJECT_CONTEXT.md)、[架构图](ARCHITECTURE.md)、[代码地图](CODEBASE_MAP.md)、[验证结果](VALIDATION_REPORT.md) |
| 第二阶段，系统审计 | 已整理 13 项问题和产品边界。原有双库回归通过 306 项，按方言跳过 5 项。 | [技术审计](AUDIT_REPORT.md) |
| 第三、四阶段，目标架构与路线图 | 已选 B 渐进式架构升级。新任务隔离、历史任务兼容、成功计次默认关闭。 | [决策对比](DECISIONS.md)、[升级路线图](ROADMAP.md) |
| 第五、六阶段，代码实施与验收 | R1 主链路和 R2–R4 的部分改进已在独立分支实现。双库 396 通过，7 跳过。 | [阶段交付报告](DELIVERY_REPORT.md)、[成功计次](USAGE_ACCOUNTING.md) |

当前工作区为 codex/muse-gradual-upgrade。未发布、未修改生产库。保留单实例约束，公开 OSS 不变。三档本地交替压测通过。Linux ARM64 镜像构建、SQLite 恢复和两套独立 Compose 环境之间的恢复均已通过。切流前检查真实上游、OSS、目标平台和生产规模的恢复能力。
