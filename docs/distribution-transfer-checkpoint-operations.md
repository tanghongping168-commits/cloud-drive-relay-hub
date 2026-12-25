# 远端任务持久留证

日期：2026-10-22。当前 schema **v13**。这是 G19 的留证环节，只接入现有
夸克/UC 主转存流程，不是完整自动远端回查/孤儿处理交付。保留其他六种
客户端和既有收费、任务期限、兜底及人工核对流程。

## 写入边界

复用原 worker、客户端基类回调和 SQLite 事务。只有声明 checkpoint v1 的
两个适配器在受控 worker 上下文内记录；旧 MAIN 调用不装配 recorder，
独立 task/删除/广告子任务不会冒充主转存证据。

| 阶段 | 提交时机 | 有限证据 |
| --- | --- | --- |
| save_submitted | 收到保存任务 ID、首次轮询前 | 保存任务 ID、名称 |
| saved | GET task 完成、广告处理前 | 同一保存任务 ID、原顶级文件列表 |
| share_prepared | 原广告处理结束、新建分享请求前 | 分享文件子集，无虚构任务 ID |
| share_submitted | 收到分享任务 ID、首次轮询前 | 分享任务 ID、同一文件列表 |
| share_completed | GET task 完成、获取最终链接前 | 同一分享任务 ID、分享 ID、文件列表 |

`transfer_checkpoints` 每任务最多五条，绑定原 job/owner/账号/凭证代际。
相同证据回放不写新行；冲突、乱序、外来文件、错误类型/标识/编码和超限
拒绝。代际/归属变化、停用、失效、任务租约过期或进入待核对后不得追加。
只接受白名单字段，不保存 Cookie、提取码、stoken、请求头、原链或完整响应。

任务/分享标识限定 1-256 个 ASCII 字母、数字、下划线或连字符；最多 1000
个文件且编码后不超过原 file_id 的 8192 字符边界，拒绝 root/0、路径和
重复项；名称最多 1024 字符，整份证据最多 16384 字符。
UPDATE、DELETE 和 INSERT OR REPLACE 均被触发器阻止，应用幂等不依赖
REPLACE。预检检查表、复合主键和三项保护触发器存在，缺失则失败而不修复；
这不是防御数据库管理员恶意篡改的承诺。

留证提交失败会中断 store，不进行下一步网盘请求；原 worker 将可能已有
副作用的任务转为 reconciliation，不猜测失败、不重新转存，冻结仍按原
超时规则释放。留证不登记资源、不 capture、不生成自动清理创建证明。

## 总站核对

原 `/admin/api/distribution/recovery/transfer/<id>` 增量返回
`remote_checkpoints`，原详情窗口显示阶段、任务/分享/文件 ID。只在已认证
MAIN 管理员入口可见，响应 no-store，无代理/访客同名 API。名称不增加到
页面，标识用 textContent，不拼 HTML；原对象编号首项及关闭/确认方式保留。
详情 HMAC 包含留证快照。

这些 ID 只供定位核实：saved 文件可能已在广告处理阶段变化；prepared 不
证明请求已发出；任务/分享 ID 不等于当前账号仍拥有整批文件。不能仅据
列表手填“确认成功/确认无结果”，更不能当成直接删除授权。

## 迁移与保留

新增表仅由原显式备份迁移命令创建，导入/启动不执行 DDL。副本验收后，
排空旧 worker 并在维护窗口迁移至 v13，禁止不同 schema 预期混跑。本轮
只迁移临时库，未动生产库。证据随数据库一致性备份，账号删除仍保留原
历史快照，不能冒充当前账号或代际。

不自动删除留证，不增加 worker/计划任务、远端查询或删除权限。不改变
D12 七天云盘文件、D13 24 小时元数据或 D14 24 小时导出规则。
上述为 v12 留证模块自身的边界；后续 v13 自动查询在原 worker 中独立
默认关闭，见 `distribution-remote-recovery-operations.md`，不会把留证当删除授权。

## 验证与缺口

`test_transfer_checkpoints.py` 覆盖顺序/幂等/不可变/REPLACE、并发、防错
归属、代际/租约/停用、输入边界、事务故障、账号删除保留、v11 备份升级/
失败回滚、MAIN HTTP 权限，以及两个真实 spawn/kill 边界。强杀前后核对
SQLite WAL/FULL、完整性、外键和冻结，不连接真实网盘。
`test_cloud_task_completion.py` 真实运行两个适配器/worker/临时账本，
覆盖各留证阶段故障后停止下步、未知分享响应只留 prepared、正常收费和
原失败/超时不扣款。原导出 v10 夹具同步移除后续 v11/v12 对象再升级。

```text
python scripts/run_checks.py
npm test
node --test tests/recovery-checkpoints.test.cjs
```

第三条为新增 3 项 VM/DOM 检查，已加入 CI 定义；未改 package、锁、构建
政策或依赖。它不是实际浏览器/手机布局验收，CI 定义也不等于 CI 已实跑。
完整结果和中间失败以 implementation-progress 及实际报告为准。

**后续与剩余 G19**：v13 已实现两平台的有界查询、身份/文件/现有分享
复核及原领取恢复，超期不追扣，见独立运行说明。其他六平台、完整孤儿
归属/引用处理、历史代际及收到 task ID 到本地提交前被杀/受理但丢响应
等未知窗口仍保留，不能声称覆盖全部。真实账号、手机绑定、Linux/负载、
浏览器及原上线门槛不变。
