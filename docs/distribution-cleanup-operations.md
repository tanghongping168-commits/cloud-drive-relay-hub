# 代理临时文件七天回收

规则 D12 于 2026-10-20 确认。代理网盘文件自动清理默认关闭，逐平台验证以后才填写清理名单。D13 的票据/访客规则、D14 导出回收和 v19 MAIN 存储清理是各自独立的任务。代理文件删除仍要求本页列出的远端证明。MAIN 手动清理入口和调度见 [部署指南](deployment_guide.md)。

## 可回收范围

仅处理正常转存 worker 在同一事务中登记的、新建代理资源。证明绑定创建任务、owner、账号、凭证代际、官方账号标识和返回文件 ID；历史行、手工登记、人工补录的未知副作用不自动补造创建证明。MAIN 仍由原清理流程管理。

以创建时间、最后成功领取及临时引用最后访问的最晚时间为准，至少保留七天。清理前再次检查：临时引用到期、领取重放到期、无 pending/reconciliation 领取、账号无排队/运行/待核对转存、无其他资源或分享的重叠/未知文件引用、无有效账号租约。

自动回收要求官方账号身份与创建证明一致，且凭证代际未变。无法证明仍是同一物理账号时跳过，不能仅凭备注相同删除。平台返回新的令牌造成代际变化时，旧资源可能因此保守跳过；后续需增加受验证身份迁移流程，不能简单忽略代际。

只允许经过真实验收并被运维明确批准的平台文件 ID。根目录、路径、畸形列表、重复/嵌套 ID 不放行。**百度目前返回路径而非可防路径复用的删除标识，不能自动回收**，需人工核对或后续稳定标识适配。其他平台也不因列在客户端映射中就自动批准。

系统不会扫描代理整个网盘。代理应避免把私人文件移入系统创建的临时目录或复用其输出；实际网盘目录移动、目录新增私有文件、分享取消和回收站行为仍需专用账号验收。当前不能声称已证明八个平台所有文件层级均可安全自动删除。

## 执行和栅栏

```text
python scripts/distribution_cleanup_ops.py --database <database-path> plan --limit 50
python scripts/distribution_cleanup_ops.py --database <database-path> plan --after <next_after>
python scripts/distribution_cleanup_ops.py --database <database-path> uncertain
python run_agent_cleanup_worker.py --database <database-path> --once
```

`plan` 和 `uncertain` 只读，不联网、不删除；计划只列有创建证明的候选，`eligible` 不是生产平台批准或外网删除已完成。`next_after` 非空须继续分页。

实际 worker 要求 `DISTRIBUTION_ENABLED=true`、`DISTRIBUTION_CLEANUP_ENABLED=true`，并在 `DISTRIBUTION_CLEANUP_APPROVED_CLOUDS` 明确填写通过真实验收的平台中文名。默认空列表，未知平台和百度拒绝启动；不能先填全平台来绕过验收。守护进程应监控失败并告警。

全局一次只抢一个删除任务、每轮扫描最多 100 个候选，持久游标避免老的阻塞条目饿死后续资源。抢占即阻止该资源继续缓存交付或重新登记；账号独占租约及最终代际检查在远端删除前完成，不跨网络持有数据库写锁。

远端意图先提交。夸克/UC 额外等待删除异步任务完成；迅雷必须整批成功。超时、部分删除、返回无法证明成功、租约丢失、删除后落库失败，一律进入待核对，不盲目重发。未发出远端删除的准备阶段过期才可自动恢复。

确认成功后保留资源墓碑、创建证明、领取和全部账本，只标记资源不可用、临时分享已回收；不对历史领取退款、再次扣费或删除审计。资源/历史任务仍有引用时账号不能强删，代理可先停用。

## 人工核对

```text
python scripts/distribution_cleanup_ops.py --database <database-path> resolve --resource <ID> --actor <operator-id> --confirmed-deleted --apply
python scripts/distribution_cleanup_ops.py --database <database-path> resolve --resource <ID> --actor <operator-id> --confirmed-not-deleted --apply
```

仅受信运维使用。必须在正确物理账号核查整批文件；“网络超时”“没看到文件”不是确定删除。确认全部删除后完成墓碑；确认整批未删除时释放栅栏，才允许后续重试。部分删除不能用任一选项草率结案，应继续核查并最终确认全部目标已删除。

## 未覆盖部分

- 未返回文件 ID 的部分转存/孤儿目录，仍由转存待核对流程定位，不猜测删除。
- 未提供官方账号身份、历史无创建证明、代际变化、路径型删除需人工/后续适配。
- 未完成真实平台删除、回收站、目录层级变化与专用账号演练，生产自动清理保持关闭。

专项：`python -m unittest discover -s tests -p test_distribution_cleanup.py`。包括真实多进程抢占、七天边界、活跃引用、迟到结果、事务失败、人工核对及客户端异步完成语义。
