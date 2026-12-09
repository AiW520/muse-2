# 已有工作区恢复

账号页新增“唤醒并检测”，对应管理员接口 `POST /api/accounts/{id}/recover`。仅管理员会话可调用；账号必须启用、不处于上游冷却期，且没有生成或其他维护操作占用。导入、普通“检测”和批量检测仍不自动唤醒。

流程：通过账号绑定代理读取会话 → 确认工作区已分配且有 VM ID → 必要时对同一工作区提交一次原协议唤醒请求 → 约每 2 秒查询一次、等待窗口 60 秒（截止时已发出的最后一次 HTTP 查询受独立传输超时约束） → 确认状态为 `RUNNING` 或 `UNKNOWN` 且连接地址存在（UNKNOWN 只允许继续协议验证） → 获取 Hatch Token → Noise 连接 → 验证订阅。网络请求和协议验证耗时另计。已有运行中的工作区直接验证协议，不发送唤醒请求。

不会分配、租用或购买新工作区；禁用/删除及不支持的 confidential 工作区不唤醒。上游拒绝、限流或网络错误立即停止，不更换账号或出口重试。429 按 Retry-After 设置冷却；唤醒 HTTP 200 不等于就绪，UNKNOWN 本身不能判为成功或失败；存在已分配工作区和连接地址时，以 Token、Noise 及订阅完整验证决定是否可用。等待过程中 VM ID 变化时停止，不操作新 VM。只有全部协议验证通过才标记可用。

失败结果包含 `error_code`（工作区相关错误）以及 `workspace.verification_stage`、`workspace.wake_requested`。账号页直接显示中文失败阶段和说明。新增诊断信息复用已有 `workspace_json`，无新增数据库列、无需迁移；旧 JSON 缺失这些字段时仍可读取。公开信息不包含 VM ID、连接地址、Cookie 或 Token。接口异常不会直接返回未过滤的上游响应。

恢复操作沿用账号维护锁（Redis 部署使用现有分布式容量租约）。同账号并发修改/检测被拒绝；接口连接断开时已进入线程的网络调用不会被立即强行中断，维护锁保持到实际操作结束。服务重启不自动续跑，需检查最新状态后手动检测。前端操作中禁用检测按钮，防止同页重复点击。

## 自动化验证

`tests/test_workspace_recovery.py` 覆盖等待就绪、单次唤醒、无需唤醒、未分配/禁用/删除拒绝、超时、401/403/429/503 停止、工作区变化、confidential 拒绝及取消。

`tests/test_authorized_accounts.py` 覆盖管理员鉴权、账号锁、启停、冷却、订阅失败不能入池、诊断持久化和审计。`tests/test_auth_transport.py` 保留 HTTP/Noise 代理一致性与普通检测不唤醒约束。

真实上游结果以本次实测记录为准，模拟测试不保证上游会成功唤醒。

## 2026-12-09 本地验收结果

- 更新运行于 `http://127.0.0.1:8090`；本次未同步更新远端测试服务器。
- 全量本地回归：138 passed / 10 skipped / 1 warning，9.66 秒。未配置本轮 PostgreSQL/Redis 集成测试 URL，对应测试跳过；TestClient 有一项依赖弃用提示。JS 语法、Python 编译、diff 空白检查通过。
- 升级前本地备份：`data/backups/20261209T081100477397Z`。无新增数据库列或版本迁移，诊断信息加入现有 JSON 字段。
- 已使用用户明确授权的本地账号实测。代理检测成功（979ms）；已有工作区唤醒请求得到成功 HTTP 响应，但随后连续查询仍为 `assigned / UNKNOWN / hatch_vm`。
- 最终恢复耗时 64.4 秒，结果为 `workspace_required / workspace_wait_timeout`，阶段 `workspace_wait`，`wake_requested=true`。账号未标记为可用，未进入 Token、Noise、订阅或模型生成。
- 实测暴露了临近等待截止时间时过度缩短 HTTP 超时、可能误判代理失败的问题，已改为独立传输超时；真正 HTTP 超时不会仅因存在代理就将共享代理判为失效。增加了回归用例，修复后重启并复测，得到上述明确的工作区等待超时结果。
- 上述为第一次验收记录：当时只能确认状态字段未变为 RUNNING，不能证明工作区实际不可用。随后用户在官网成功聊天，独立协议诊断在 UNKNOWN 下完成了 Token、Noise 和订阅，证明本地状态判断过严。已修正为允许 UNKNOWN 进入完整协议验证，不改写上游状态，不直接标记可用。

## UNKNOWN 兼容修正与真实文本调用成功

用户提供官网聊天成功的截图后，使用同一本地授权账号继续验证：普通和实时 session 均返回 `assigned / UNKNOWN / hatch_vm`，但独立诊断仍成功完成 Token、Noise 和订阅，耗时 5.12 秒。因此 UNKNOWN 仅代表状态不明确，不能作为禁止协议验证的条件。

已允许拥有既有 VM ID 和连接地址、状态 UNKNOWN 的账号进入原协议验证链路；不伪造 RUNNING，不跳过上游鉴权，不因 UNKNOWN 直接标记可用。未分配、禁用、删除和不支持的 confidential 工作区仍被拒绝。新增覆盖 UNKNOWN 进入 HTTP/Noise、订阅失败禁止入池及缺失连接地址的测试。

修正后全量本地测试 **142 passed / 10 skipped / 1 warning，9.94 秒**。实际本地接口验收：

- 普通账号检测：9.29 秒，`ok=true / state=valid / verification_stage=complete`，原始 `vm_state=UNKNOWN` 保留，`wake_requested=false`。
- `POST /v1/chat/completions`，模型 `muse-spark`，非流式，提示“请只回复：连接测试成功。”：**HTTP 200，12.68 秒**，真实上游回复“连接测试成功。”，finish_reason 为 stop。
- 本次只确认该账号的一次文本生成；未据此宣称图片、视频、真实并发或长期稳定性已通过。
- 本次修正只更新本地 8090 服务，远端测试机仍需另行同步。

## 后续账号入口与 API Key 验收

新增单个/批量检测、显式恢复、两种凭证更新入口的成功与订阅失败回归，并在 SQLite/PostgreSQL 上验证旧 `workspace_required` 状态只会在完整订阅成功后恢复。账号列表和详情展示一致，页面对已验证的 UNKNOWN 增加明确说明。后续真实普通检测再次成功（9.52 秒）。

图片/视频 API Key 实测额外发现并修复历史媒体串结果，详情和最新 238 项回归结果见 [真实验收记录](live-acceptance-20261209.md)。上述早期仅文本验收记录保留作为排障历史。
