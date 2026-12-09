# 测试机部署记录（2026-12-09）

结论：已完成独立测试部署，可进行管理与授权账号接入验收；不是生产上线批准。多租户、多 Worker、可恢复执行队列、真实 Muse 生成及长期稳定性尚未完成验收。

## 部署信息

| 项目 | 实际配置 |
| --- | --- |
| 测试入口 | `http://192.168.50.207:18093` |
| 远端目录 | `/home/lichenyi/muse-gateway-test-20261209` |
| Compose project | `muse-enterprise-test` |
| Compose 文件 | `docker-compose.yml` + `compose.test.yml` |
| 运行环境 | Debian 13 x86_64 / Docker 26.1.5 / Compose 2.26.1 |
| 镜像 | `muse-gateway:test-20261209` |
| 镜像 ID | `sha256:3ceafa940ea3812d420fd1d1ee0a7ac350cfb72b8dd357899fa1a3b889ecb2a2` |
| 服务 | 单实例网关、PostgreSQL 15、Redis 7；数据库与 Redis 不发布宿主机端口 |
| 独立卷 | `muse-enterprise-test_postgres`、`muse-enterprise-test_redis`、`muse-enterprise-test_media` |
| 资源上限 | 网关 2 CPU / 1 GiB；PostgreSQL 1 CPU / 512 MiB；Redis 0.5 CPU / 128 MiB |

未覆盖已有服务、80/8090/8091 端口或本机用户数据库。测试入口使用局域网 HTTP，正式对外提供服务前需配置 HTTPS 与访问控制。

源码包 SHA-256：`75b64850bf935d1d562d487e64cefda784e99973988f88af236a0f1e78cf321d`。源码包包含当前未提交改动，远端 `manifest.json` 记录逐文件哈希；后续测试与文档修订单独同步，应用镜像没有改变。镜像依赖尚未完全锁定，后续重新构建不能保证依赖完全一致，应保留本次镜像 ID 和依赖快照。

管理员用户名 `admin`；随机密码与 SSH 密码不同。远端 `.env.deployment`、`admin-access.txt` 权限为 0600。当前工作站登录信息位于 `.tmp/deployment/test-server-admin.txt`，该目录已被 Git 忽略。不要将这些文件提交、贴入日志或发送给 API 调用方。

## 已执行验证

- 实际 Docker 构建、Compose 启动及三服务健康检查。
- 从工作站访问 `/readyz` 返回 200，数据库、Redis 协调和任务受理状态正常。
- 未登录访问管理配置返回 401；管理员登录成功。
- 创建临时 API Key；模型限制仅返回授权模型，普通查询不包含完整 Key。
- 禁用 Key 后鉴权返回 403，重新启用恢复调用。
- 空账号池生成返回真实错误 `502 / empty_pool`，调用额度退还，没有伪造生成结果。
- 强制重建网关容器后，原 API Key 与数据仍可用；临时测试 Key 及测试状态文件已清理。
- 浏览器可打开登录页。
- 自动化回归使用镜像内实际依赖、独立 PostgreSQL schema 和 Redis 命名空间；未调用真实 Muse。

首次远端回归为 176 passed / 3 failed / 4 skipped。两项健康检查因测试继承 Compose 的 Redis 配置但没有执行启动初始化而失败，已显式隔离本地协调测试，并补充未初始化协调器必须返回 503 的断言。另一次 PostgreSQL 子进程启动未在 20 秒内就绪，单独复跑两种数据库的重启测试均通过；增加就绪状态诊断，最终完整复跑 **181 passed / 4 skipped / 1 warning，121.12 秒，退出码 0**。未扩大超时或删除断言。本机新增健康检查测试 4 项通过。

## 稳定性问题：尚未解决

最终巡检发现网关 `/readyz` 返回 503，数据库与 Redis 检查正常，但 `accepting=false`。PostgreSQL 日志显示 2026-12-09 **14:44:13（Asia/Shanghai）**，一个服务进程退出码为 2，数据库随后终止其他连接并自动恢复，至 **14:44:36** 恢复接受连接。三个容器均未重启，Docker 未记录容器 OOM；这不能排除其他宿主机或进程资源问题，根因尚未确定。

网关因数据库实例锁丢失按设计停止受理，未自动重新抢锁。只重启本项目网关后 `/readyz` 恢复 200；最终三个服务均为 healthy，管理员登录与临时 Key 清理检查再次通过。回归没有真实上游任务在执行。**该数据库异常与故障恢复流程仍需排查、演练，不能批准正式上线。** PostgreSQL 首次启动测试超时发生于另一时间，不能武断归因于本次异常。

## 运维命令

以下命令在测试服务器执行，只操作本项目：

```sh
cd /home/lichenyi/muse-gateway-test-20261209
sudo docker compose --env-file .env.deployment -f docker-compose.yml -f compose.test.yml -p muse-enterprise-test ps
curl -f http://192.168.50.207:18093/readyz
# 查看网关日志（不要公开可能包含业务信息的完整日志）
sudo docker compose --env-file .env.deployment -f docker-compose.yml -f compose.test.yml -p muse-enterprise-test logs --tail 100 gateway
# 重启网关
sudo docker compose --env-file .env.deployment -f docker-compose.yml -f compose.test.yml -p muse-enterprise-test restart gateway
# 停止本测试项目，保留数据卷
sudo docker compose --env-file .env.deployment -f docker-compose.yml -f compose.test.yml -p muse-enterprise-test stop
# 恢复启动
sudo docker compose --env-file .env.deployment -f docker-compose.yml -f compose.test.yml -p muse-enterprise-test up -d
```

不要使用 `down -v`，它会删除本测试项目的数据库及媒体卷。备份与恢复见 [部署文档](deployment.md)。

## 接入与限制

后台导入用户合法授权的账号并完成实际认证检测，再在设置页创建独立 API Key。中转站 Base URL 为 `http://192.168.50.207:18093/v1`，使用 `Authorization: Bearer <API_KEY>`。管理员密码不作为 API Key。

当前未导入真实账号，不能完成真实文本、图片、视频生成验收。多账号调度与单账号串行已实现，真实吞吐量仍取决于账号授权、上游许可、额度、模型耗时及出口质量；不得用模拟测试推断上游并发能力。完整功能缺口见 [实现状态](implementation-status.md)。
