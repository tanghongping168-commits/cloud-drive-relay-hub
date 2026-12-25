# 夸克与 UC 异步任务完成判定复审

日期：2026-10-22。仅修补既有客户端轮询；不是 G19 自动远端回查交付，
不是网盘官方协议认证，也不代表真实账号验收通过。

## 问题与修补

原 `QuarkPanClient.task` 与 `UcPanClient._wait_task` 在检查失败前，
只要看到 `save_as_top_fids` 或 `share_id` 就返回成功。响应中的部分结果
或失败残留标识因此可能绕过任务状态，继续分享并进入资源登记/积分结算。
UC 对非对象响应也缺少防护。

保留原 GET `/clouddrive/task` 的整数状态契约：仅 `2` 完成；`3` 失败；
其他整数保持既有有界轮询。外层错误、非对象数据、缺失或错误类型状态
均不判成功。文件/分享标识不再替代完成状态。Quark 返回外层响应、UC
返回 data 的既有接口不变；完成但没有结果字段的删除任务仍可返回。
没有新依赖、数据库变更、自动重试远端写入或新增删除权限。

## 可复现证据

`tests/test_cloud_task_completion.py` 包含 8 项轮询测试和 4 项交付链路
测试，每项分别覆盖两种客户端；不能把 subTest 数量当成独立测试数量。
只替换 `_request` 传输和 sleep，真实执行轮询代码。交付链路复用既有
临时数据库夹具和真实 worker/资源登记/积分服务，不替换 store、轮询、
结算或超时恢复实现。模拟目录为空，绝不触发真实广告清理。

- 0/1 状态的部分文件列表、尚未完成的分享 ID 必须继续等待。
- 3 状态带残留文件/分享 ID 必须失败；外层 401、错误类型不能翻成成功。
- 完成状态的既有返回形状保留；永远未完成按原轮询次数结束。
- 两个文件完成后才能进入分享；分享完成后才能获取最终 URL。
- 成功路径实际 10→9、冻结归零、仅一条 capture、一个代理资源。
- 保存失败、分享失败及轮询耗尽进入既有 reconciliation，不发布 URL、
  不登记资源、不 capture；下一轮不会重新提交转存。原超时恢复释放冻结，
  不把该释放解释为远端副作用已被清理。

证据目录 `%LOCALAPPDATA%/Temp/pan-cloud-task-review/`：
`checks-before/` 为轮询原问题复现（含 runner 原 5 项，共 13 项，26 个
失败 subTest/3 个错误）；`checks-poll-fixed/` 为轮询修补；
`checks-chain/` 保留首次集成测试的 8 个字段名断言错误，实际 resources
字段是 tenant_id，不能据此更改业务 schema；`checks-chain-fixed/`
为更正断言后的 **17/0/0/0**（12 项新增 + runner 原 5 项）。
全仓最终结果以 implementation-progress 和各实际 summary.json 为准。

## 公开源码比较与许可边界

现有扫码复用源 [quarkdownloaderpro 固定版本](https://github.com/OP404OP/quarkdownloaderpro/blob/10ba69cc7c05c59982147049a811ac3777a83f3a/src-tauri/src/quark_client.rs)
仅提供任务代理路由，不用它证明完成状态。另检索比较了
[cloud_driver_sdk 示例](https://github.com/kong-hen/cloud_driver_sdk/blob/main/test/quark_tests.py)、
[Alist 的 GET task 响应记录](https://github.com/AlistGo/alist/issues/6571) 和
[quark-auto-save](https://github.com/Cp0204/quark-auto-save/blob/main/quark_auto_save.py)
的轮询用法，只用于交叉检查，不复制实现或测试、不开启真实请求。
最后一个仓库为 AGPL，未迁入任何源码，不改变本地许可证。

这些不是官方协议保证，也不是固定兼容基准。特别是同步保存响应中嵌入
的 task_resp 可能有不同语义，不能把本次 GET task 的判定泛化至所有接口。
后续真实专用账号需要分别记录脱敏的保存、分享、删除完成/失败样本。

## 仍需验收

本次轮询复审时 G19 的 provider task ID 尚未持久保存；后续 v12 已补
Quark/UC 五阶段留证及 MAIN 展示，见 `distribution-transfer-checkpoint-operations.md`。
后续 v13 的两平台有界查询与原领取恢复见 `distribution-remote-recovery-operations.md`；
其他六平台、完整孤儿处理和未知窗口仍未实现。不确定时不重复写入、
留证或两平台局部验收都不是全量 G19 完成证明。八平台真实账号、
手机扫码绑定、实际分享归属、真实删除、目标 Linux/负载仍保留原门槛。
