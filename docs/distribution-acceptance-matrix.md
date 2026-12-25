# 分销第一版验收证据与缺口矩阵

核查日期：2026-11-04。范围保持开发手册 D01-D14、G01-G22、L01-L06、
A01-A50、R01-R08、U01-U17，不用当前已实现的子集重定义“可上线”。
这是当前源码/测试到要求的映射，不是生产签收单或测试用例自动证明器。

2026-11-04最新真实证据见
[夸克文件联调](../output/quark-live-transfer-20261104/README.md)：
专用目录/选定公开1232字节文本转存/一天分享已实际成功，匿名接收端和
真实浏览器核对文件，两个独立授权的身份一致。仅验证本次账号和选定
文件的适配器链路，不据此签收G06/G19/R02/R08、业务计费或其他平台。
下方扫码报告为文件适配前的历史检查点；最新源码回归以文件联调报告为准。
该轮三环境各1424项/JS104项全通过，325个源码文件与实际验证镜像一致；
验证镜像不是新生产候选或有效漏洞扫描，不移用历史九角色/扫描结果。

## 判定口径

- `隔离`：存在且已运行对应本地逻辑证据，仍不表示真实渠道/目标部署通过。
- `部分`：只覆盖要求的一部分，或指定数字/环境/界面尚未完整验证。
- `外部`：代码有隔离证据，但要求的真实基础设施/平台未验收。
- `缺失`：对应业务尚未实现，不能用底层函数或示例冒充功能。

每一行都必须保留；支付是最后实施，不是删去其验收范围。最终整体状态为
**未完成，release_approved=false**。外部参数仍由用户保留待定。

扫码续修当前源码的三环境各1415项/JS104项及323文件摘要见
`output/quark-resume-20261104/README.md`。新身份分支的真机身份/容量、
本人最终绑定及刷新保留一个有效账号已通过；跨授权稳定性、真实文件
与其他平台仍待验，不把单次扫码转成 G06/R02/R08 的完整签收。Linux为验证环境，新的生产镜像、九角色与
有效漏洞库门槛仍保留，旧扫描不移用。

## 证据索引

以下短名均指仓库内实际文件，而非仅存在于方案中的拟建模块。测试报告、
截图、HTTP 时序和历史失败以 implementation-progress 文末目录为准。

| 短名 | 源码/测试证据 |
| --- | --- |
| I | `tests/test_distribution_identity.py`，tenant_service/agent_auth_service |
| D | `tests/test_distribution_domains.py`，domain_service/domain_lifecycle_service |
| C | `tests/test_distribution_accounts.py`，agent_account_service/credential_vault |
| R | `tests/test_distribution_resources.py`，tenant_resources 与旧 MAIN 适配 |
| V | `tests/test_distribution_deliveries.py`，delivery_service/transfer_jobs |
| W | `tests/test_distribution_wallets.py`，wallets/point_posting |
| P | `tests/test_point_model_isolation.py`，纯模型/桥接的独立 -I/-B/-S 进程、导入闭包和外部副作用拦截 |
| T | `tests/test_distribution_worker.py`，transfer_worker_service |
| H | `tests/test_cloud_task_completion.py`，真实 Quark/UC 轮询 + 临时库领取链路；部分 ID/失败残留不能出链扣分，公开比较与边界见 cloud-task-completion-review.md |
| Z | `tests/test_remaining_cloud_completion.py`，移动部分成功/迅雷错误进度、错配/畸形/目标数量与候选证据；真实两适配器/worker/临时账本，不是六平台自动回查 |
| AA | `tests/test_aliyun_copy_completion.py`26项、aliyun-copy-completion-review.md；阿里同步/异步整批完成、状态/错误/HTTP/JSON与真实worker/临时账本，固定Apache协议结构适配，不是崩溃后自动回查 |
| AB | `test_aliyun_transfer_receipts.py`、`test_aliyun_transfer_recovery.py`及原worker/DAO/MAIN投影；v15原盘/逐项任务/分享集合，原租约只读复核与结算、两个查询结算窗口真实强杀。aliyun-durable-recovery-review.md列出实际范围；HTTP仍模拟，不是当前真实平台或完整G19验收 |
| J | `tests/test_transfer_checkpoints.py`、`recovery-checkpoints.test.cjs`，v12 五阶段留证、不可变/租约/代际、真实 WAL 进程强杀和 MAIN HTTP/VM 展示 |
| O | `tests/test_remote_transfer_recovery.py`，v13 Quark/UC 有界自动查询/身份与文件复核/原结算/超期不追扣；两个真实 WAL 强杀、MAIN HTTP 和原 worker 循环，平台仍为模拟 |
| K | `tests/test_distribution_process_crash.py`，真实 spawn/kill + SQLite WAL/FULL |
| S | `tests/test_distribution_shop_api.py`、`tests/delivery-client.test.cjs`，shop_routes/shop_search_service/delivery_client |
| Q | `tests/test_shop_search_capacity.py`、公开访问/领取容量专项及真实本地 HTTP |
| X | `tests/test_distribution_cleanup.py`、recovery/notifications/reports 专项 |
| E | `tests/test_shop_metadata.py`，shop_metadata_service/交付 worker；D13 的 24 小时元数据规则 |
| F | `tests/test_report_exports.py`、`test_report_export_crash.py`、`report-exports.test.cjs`；实际 HTTP/浏览器下载 MAIN 10036/代理 35 行、MAIN 503 后原键恢复/取消及本机百万行合成检查；2026-10-26 新增 6 项 D14 边界回归，两套 Windows 导出专项各40项及JS102项通过，见 output/export-retention-20261026/README.md；新路由用例为 Flask 测试客户端，不是新增真实浏览器验收 |
| AC | `tests/test_export_reclamation.py`与原导出worker/显式迁移/预检；v16到期义务索引、事务登记/claim确认/历史兜底，两个真实强杀、四线程并发、迁移备份/回滚、20000未来项查询预算及Windows/Linux百万历史/未来队列。当前两Windows各1364项、JS104、Linux导出相关专项83项；见export-reclamation-review.md，不作为全量Linux/新生产镜像、目标主机容量或所有文件60秒删除承诺 |
| AD | `tests/test_worker_result_fencing.py`，普通返回与完成回调共用DAO账号lease校验；正常/过期/替换/缺失及真实spawn进程接管，不出链/capture/重试、期限释放及新lease保留。两Windows最终各1367项、Linux相关82项专项；见transfer-result-lease-review.md，不是完整生产镜像或真实网盘验收 |
| AE | `test_transfer_token_rotation.py`15项与原真实worker/密文CAS/账本；修补租约内正常续签误退原链，身份代际保留、人工换号/错身份/租约栅栏和无引用合法换绑。两个真实spawn强杀、HTTP/缓存/审计失败；两Windows各1382项、Linux相关166项专项，8文件摘要一致，详见transfer-token-rotation-review.md及output/token-rotation-20261028/。原失败保留，非真实云盘或完整生产镜像验收 |
| AF | `test_xunlei_source_completeness.py`22项，真实客户端/worker/临时账本；完整有界源分页、重复/后页失败/身份和字段边界、网盘/验证码HTTP重定向/TLS/畸形响应/日志及写入前失败不扣费。详见xunlei-source-and-result-review.md；不是迅雷未知响应自动回查或真实平台验收 |
| AG | `test_large_xunlei_results.py`7项，400/1000文件完整结果、幂等/缓存逐次扣费、换号栅栏、结算回滚及真实spawn强杀；大分组引用及16MiB证据预算不足阻断，不扩展删除授权。AF/AG最终两Windows各1411项、Linux关联187项，8文件摘要一致；output/xunlei-native-20261028/保留原失败，不是新生产镜像 |
| M | distribution_migration/restore/release/preflight 及 dependency_locks 专项 |
| N | worker_health/distribution_monitor、Linux镜像全量、qa_release_container九角色/强杀/恢复/停止；上一v15 R2三环境各1331项、354应用/资产/许可匹配和当次45包全等级0见output/aliyun-durable-20261027/README.md。当前v16新生产构建未完成、GHCR TLS失败，无当前有效镜像扫描；旧库已过期，AC的Linux专项不替代完整N或目标服务器签收 |
| Y | v14 transfer_remote_intents/files、remote_intent_review/transfer_orphan/orphan_cleanup、test_transfer_orphans 与适配器测试；部分保存/原身份、历史无 ID 核对、引用/登记/删除及真实进程强杀，平台仍为模拟 |
| B | 实施记录中的浏览器截图与交互证据；已增补代理 503 原键恢复/取消/重新生成及两端 CSV 下载；2026-10-24 孤儿保留/缺标识入口见 recovery-ui-acceptance-20261024.md，选择框键盘/三主题实际1440x1000和390x844的流式、503刷新原键恢复、缓存新领收费、实际剪贴板/QR/筛选见 theme-interaction-acceptance-20261024.md；其他 MAIN/代理/主题配置与真实设备组合仍未全签收 |

K 的独立“网盘”SQLite 仅是模拟外部副作用的测试夹具，不是第二套业务账本。
它保留每次 store 调用，不能通过远端模拟幂等隐藏重复调用。强杀对象仅为
本次测试创建并确认仍存活的 Process，不停止原站、预览或任何未知进程。

## 功能模块 G

| 编号 | 当前证据 | 尚缺条件 |
| --- | --- | --- |
| G01 | I、密码容量、公开访问限制、独立代理会话、v20 一次性密码恢复码 | 目标入口/真实负载复验；需先生成并保存恢复码 |
| G02 | I 原子开店、唯一键与重放 | 默认公网店铺依赖 G03 |
| G03 | D 托管域状态机与 Host 映射 | 真实泛解析、通配证书、服务器待定 |
| G04 | D 自有域登记/TXT/HTTPS/解绑接口与页面 | 测试 CA、首签/续期/撤销真实演练 |
| G05 | 代理控制台、近 30 天经营数据、历史、通知、积分报表 | 目标部署浏览器回归，现金报表随支付 |
| G06 | C、手动账号与夸克扫码 | 八平台真实账号联调，扫码最终手机绑定 |
| G07 | R、报表/旧接口租户隔离、v20 求片归属及代理只读资源和求片 | 订单隔离随支付；目标真实数据副本回归 |
| G08 | I 字段白名单、总站统一配置 | 全量主题/配置目标环境回归 |
| G09 | S/B 三主题统一票据领取，桌面/手机流式、已入库503刷新原键恢复、实际复制/本地QR和缓存新领收费实测 | 实际断网/存储拒绝、其余配置/设备组合与目标浏览器补验 |
| G10 | V/T/H/Z/AA/AD/AE缓存、owner/代际/账号lease与持久转存；Quark/UC仅终态，移动/迅雷不完整不分享；阿里等待全部async_task明确成功；迅雷正常续签保持任务身份代际、人工换号仍阻断 | 真实专用网盘账号验证归属、真实续签及各平台状态/结果码样本；未知响应恢复不能用已收到结果的持久化冒充 |
| G11 | W/V/AD并发、冻结、结算、缓存新领取收费；普通返回操作权失效不capture，原期限释放 | 目标环境压力与故障演练 |
| G12 | 缺失；没有收款/订单闭环 | 聚合渠道名称/官方文档、微信/支付宝真实流程 |
| G13 | V/T MAIN 与原链回退、预算/权限 | 真实平台失败分类与成本验收 |
| G14 | W、运营策略、通知、bootstrap | 真实支付到账恢复与目标页面验收 |
| G15 | 总站列表/详情/暂停恢复/积分调整/审计 | 目标管理员环境复验，非真实充值 |
| G16 | F/AC领取/积分报表、同步/持久后台CSV、审计；两端正常下载、503原键恢复/取消/重新生成、24小时拒下载与索引回收、百万行生成及百万条回收合成检查 | 收款/订单/退款对账；两端手机图标与布局、实际浏览器断网/存储失败、当前完整Linux/新镜像及目标数据量 |
| G17 | Q、跨进程预算、密码工作上限 | 峰值模型、入口限流/监控、完整防刷 |
| G18 | X/C 保活、七天受控清理与引用保护 | 各平台真实删除审批；路径/未知孤儿不自动删 |
| G19 | V/T/K/H/J/O/Y/AB、人工工作台/outbox；夸克/UC与v15阿里默认关闭只读恢复；八平台部分保存/原身份/无ID核对、孤儿引用保护/现有分享登记/七天审批与删除待核对；阿里真实task/原盘/精确分享集及强杀原结算；AF/AG仅补迅雷正常源完整性/大结果及已提交结果本地恢复 | 其他五平台自动查询协议，阿里和所有真实账号/历史物理状态/私人层级与副作用复核、目标恢复；人工候选/记录或正常链路修补不冒充自动归属/平台验收，不缩减原范围 |
| G20 | M/R 显式备份、版本迁移、旧 MAIN 保留 | 生产副本与维护窗口演练 |
| G21 | M/N、固定摘要/文件 secret/启动门禁/独立编排，本地 Linux 断网运行和强杀恢复、监控、镜像扫描已通过 | 目标宿主挂载/入口/权限、真实副作用恢复和生产回滚演练 |
| G22 | unittest/JS/CI 定义与隔离 HTTP/部分 UI | 所有 A/R/U 外部项与目标 CI 实跑 |

## 核心 A01-A32

| 编号 | 状态 | 当前对应断言与缺口 |
| --- | --- | --- |
| A01 | 隔离 | I.same_registration_replays_same_shop：首建后重发 10 次，全部对象数量不变；另有并发重放 |
| A02 | 隔离 | I 并发用户名、两线程争同 slug、第五次命名成功/五次耗尽/原键恢复、主键/触发器错误不误重试且无孤儿；生产入口负载仍由 A50/目标环境验收 |
| A03 | 外部 | D 拒绝未验证/解绑/过期 Host；真实证书缓存场景待验 |
| A04 | 隔离 | D.other_tenant_cannot_enumerate_change_verify_or_detach，无跨店更改 |
| A05 | 外部 | D 绑定及 Host 同 owner 模型；默认/自有真实域名未配置 |
| A06 | 部分 | C/R/W/X 覆盖账号/资源/流水/导出；尚无支付订单模块 |
| A07 | 隔离 | I.api_rejects_hidden_permission_fields、C 验证及联系方式白名单 |
| A08 | 外部 | T.complete_transport_to_resource_bill_and_response、H 两客户端真实轮询到结算 10→9；真实分享收益账号/GET task 协议未验 |
| A09 | 隔离 | V.cached_new_delivery_always_charged_but_same_key_replays，缓存新领取仍扣分 |
| A10 | 隔离 | V.real_process_duplicate_requests_charge_once：四进程处理同键 50 请求，单领取单消费 |
| A11 | 隔离 | V.replay_conflict_and_expiry_never_create_new_charge，改 result_id 冲突 |
| A12 | 部分 | S/B 三主题流式后桌面/手机实际复制与剪贴板文本一致、重复复制不收费、本地QR/打开目标属性；未打开模拟官方分享地址，不冒充外部访问或跨应用验收 |
| A13 | 隔离 | S/Q 搜索与流式无积分，V 轮询无扣款，C 检测不调用 store |
| A14 | 隔离 | V.fifty_receipts_compete_for_last_single_point：余额 1、50 个不同请求、1 代理/49 MAIN、无负余额 |
| A15 | 外部 | R.cache_never_falls_back_to_another_owner、V/T owner；两家真实账号所得分享仍须联调 |
| A16 | 隔离 | V.zero_balance_does_not_return_old_agent_cache |
| A17 | 隔离 | V.missing_disabled_invalid_full_agent_uses_main_no_fee、T 已证明未写入的失败回退 |
| A18 | 隔离 | V/T 明确 MAIN owner、不向代理扣费，公开结果不泄漏内部字段 |
| A19 | 外部 | V.main_without_account_returns_original_without_origin_label；真实 MAIN 异常仍待验 |
| A20 | 部分 | 已知 bad/locked/空来源拒绝；实际缺提取码的平台错误识别与针对性前台提示未全部验收 |
| A21 | 隔离 | W.depletion_exact_boundary_and_recharge_restore、运营策略测试，168 小时前后边界 |
| A22 | 隔离 | W.partial_recharge_does_not_reset_depletion；真实支付仍由 A33-A39 验收 |
| A23 | 部分 | W 内部入账可恢复状态；不能据 credit_points 证明真实充值到账 |
| A24 | 部分 | W.suspended_shop_can_receive_credit_but_not_capture；真实支付回调未接 |
| A25 | 隔离 | W.held_points_do_not_start_depletion、V 冻结边界 |
| A26 | 隔离 | V/S/E：本人保留的过期票据 410，跨店/跨访客/缺失/已回收票据 404，身份过期 403；手册明确原隐藏对象契约，不修改既有安全行为 |
| A27 | 隔离 | V 合法原键重放先于当前余额策略，不重复收费 |
| A28 | 隔离 | V.replay_conflict_and_expiry_never_create_new_charge，过期不换键建单 |
| A29 | 外部 | R/C/V 代际/停用/清理栅栏；真实令牌轮换和各平台分享状态待验 |
| A30 | 外部 | X 活跃引用、owner、租约、墓碑保护；真实物理删除尚未审批 |
| A31 | 部分 | I/S/发布入口代理测试覆盖 Host/Cookie/Origin/伪造头；目标 HTTPS/反代待验 |
| A32 | 部分 | S 店铺拒绝旧全局 REST/SSE/资源路径、安全票据；真实入口和全部 MAIN 回归未签收 |

## 资金与恢复 A33-A50

| 编号 | 状态 | 当前对应断言与缺口 |
| --- | --- | --- |
| A33 | 缺失 | 无真实聚合下单/回调/1000 分订单入账；W 内部信用不是收款证据 |
| A34 | 缺失 | 微信、支付宝真实渠道均未接入 |
| A35 | 缺失 | 缺支付订单/渠道交易号唯一性及通知/查单并发 |
| A36 | 缺失 | 缺渠道验签及商户/金额/币种/订单联验 |
| A37 | 缺失 | 未有支付前台返回与服务端付款状态闭环 |
| A38 | 缺失 | 无查单/延迟成功/关单一致性 |
| A39 | 缺失 | W 已有价格版本，尚无支付订单报价快照 |
| A40 | 隔离 | V.price_snapshot_survives_change_while_pending、W reservation 旧价格 |
| A41 | 隔离 | W 调用方回滚、V/X 故障注入、K 结算事务中途强杀，全笔不半写 |
| A42 | 部分 | K 7 个、J 2 个、O 查询后/结算后 2 个及 Y 文件留证提交前/后和孤儿删除发出后真实 spawn/kill/WAL 场景；N 已在本机 Linux 容器执行，网盘仍为模拟，目标宿主、真实账号/密钥/监督及全部远端回查窗口待演练 |
| A43 | 部分 | V/X 原不确定/期限/换代/迟到；O 过期成功不追扣、查询中可信人工转 MAIN 不被迟到查询覆盖；真实竞态及全部历史孤儿副作用仍待验 |
| A44 | 部分 | 通知真实多进程单次消费、V 租约、K 重启；N 本地 Linux 九角色真实启动/停止及转存强杀检测/重启通过；生产全部 worker/outbox 杀停组合未验 |
| A45 | 隔离 | W.reconciliation_detects_out_of_band_balance_tampering、audit_deliveries 重算/锁定 |
| A46 | 部分 | X/E/F/AC/J/O/Y/AB 保留账本/领取历史/导出审计/远端证据，D13/D14有边界测试；v16只移除回收义务/到期临时文件，百万历史摘要保持，MAIN本地删除保留孤儿核对历史；支付订单仍不存在，生产保留/清理未演练 |
| A47 | 部分 | M/R/J/O/Y/AB/AC备份/重复/失败回滚、自定义字段、v11至v16增量与CLI备份保留；v15→v16百万行临时库备份回填有两系统证据，真实库副本升级及维护排空未演练 |
| A48 | 缺失 | 离线 DB 恢复可测，但支付订单/外部差异回查尚未实现，禁止旧库直接重放 |
| A49 | 部分 | X reports/entries 按 mode、payer、beneficiary 分离；现金/真实网盘收益不显示为已核实 |
| A50 | 部分 | 公开注册/搜索/MAIN/领取预算、真实多进程竞争和搜索 HTTP 饥饿修复；目标硬件/P95/入口防刷仍待定 |

## 原功能与交付 R

| 编号 | 状态 | 证据与缺口 |
| --- | --- | --- |
| R01 | 部分 | test_full_upgrade、test_search、API scope 和旧 MAIN 适配；真实源/全页面基线回归未全补完 |
| R02 | 外部 | C、test_account_csv、调度/token 单测；八平台真实令牌/容量待验 |
| R03 | 部分 | R、test_browser_qa_regressions、JS import 与健康/清理；真实云盘删除和目标页面仍待验 |
| R04 | 部分 | B/Tailwind4及三主题实际1440x1000/390x844流式、复制/QR、503刷新原键恢复/缓存新领收费已补验；MAIN/代理其余页面、主题配置/设备和物理断网组合未全补完 |
| R05 | 部分 | 热搜/求片开关、SEO/配置单测；全部三主题/公告/友情链接的最新真实交互未全签收 |
| R06 | 缺失 | 无支付 PC/手机与到账处理中功能验收 |
| R07 | 部分 | N/Y/AA/AB的v15 R2 Linux候选、三环境各1331项及九角色为历史检查点；当前v16最新AF/AG关联187项为Linux专项，AC百万队列为先前专项；新生产构建与完整Linux/九角色未通过，不能移用旧候选；目标主机host network/挂载/入口/回滚仍未验 |
| R08 | 外部 | 模拟适配器不等于真实八平台专用账号/文件验收 |

## 源码复用 U 与账本 L

| 编号 | 状态 | 证据与缺口 |
| --- | --- | --- |
| U01 | 部分 | upstream-reuse-manifest、许可/摘要、Python/npm 哈希锁；所有目标镜像及完整分发复核尚未执行 |
| U02 | 隔离 | I 注册事务触发器失败、并发唯一性，无上游内部 commit |
| U03 | 隔离 | I/C/R/S/X 以会话身份与对象 owner 拒绝伪造参数 |
| U04 | 部分 | I 会话撤销/改密、后台任务显式 owner、公开请求上下文隔离；全部复用线程/停用组合待目标环境复验 |
| U05 | 隔离 | W/V 真实多进程同文件竞争；新增 50 不同领取争最后 1 分 |
| U06 | 隔离 | W/V 幂等摘要冲突、跨店拒绝；支付对应部分尚缺 |
| U07 | 部分 | point_posting/W 拒绝非整数/bool/float/越界；支付 amount_fen 尚未实现 |
| U08 | 隔离 | W/point_posting 平衡映射、零和及可用/冻结边界 |
| U09 | 部分 | W/V/K 单事务、真实强杀回滚；订单分支未实现 |
| U10 | 缺失 | 聚合渠道真签名/证书轮转/原始报文规则未接 |
| U11 | 缺失 | 两支付方式的渠道通知/查单竞争未接 |
| U12 | 缺失 | 支付超时/查单/关单/异常恢复未接 |
| U13 | 外部 | D provisioning/permission 无 active 循环；真实测试 CA 首签待验 |
| U14 | 外部 | D 解绑/失效拒签、Host 拒绝与过期栅栏；真实 TLS 缓存场景待验 |
| U15 | 部分 | 本项目自有域页面/真实本地 API 有 B 证据；S07 源码未采用，不把“看过”写成已搬运，真实默认域可用性待验 |
| U16 | 部分 | M/N/AA/AB/AC/AD/AE/AF/AG哈希锁、SQLite3.54.1及旧Linux九角色；当前v16两Windows各1411项，最新Linux关联187项为专项，JS104/npm零告警为同日先前导出检查点；新生产构建/有效库扫描未通过，旧v15归档354文件与过期库不能移用，目标主机/GitHub CI实跑未验，旧解释器仍拒绝 |
| U17 | 部分 | P 新进程导入/构造/拦截器及 W 实际过账；Windows 3.11/3.14 与本地 Linux 全量回归通过，无 engine/store/第二库；目标服务器复验仍保留 |
| L01 | 隔离 | point_posting/W 非空、平衡、归属及异常检查 |
| L02 | 部分 | 内部整数 PTS 已校验；支付人民币 amount_fen 分支尚缺 |
| L03 | 隔离 | 本地 signed-delta 到模型借贷映射，余额按 delta 求和 |
| L04 | 隔离 | wallets 调用方连接、CAS、savepoint/整体回滚，K 验证进程中断 |
| L05 | 部分 | tenant/kind/business_ref/digest 与 delivery 原子；支付订单尚缺 |
| L06 | 隔离 | reserve/capture/release/reversal 及恢复留证；不以此代表所有外部副作用可自动恢复 |

## 当前处置顺序

1. 三主题店铺核心浏览器链路已定向补验；继续其余MAIN/代理页面、配置/设备及新发现的断链复核，不能先签全绿。当前镜像审计还须通过新时效/完整覆盖门禁，不能挪用旧报告。
2. 本地 Linux 镜像、原生 SQLite、监控与导出故障交互已补验；继续补自动远端回查/孤儿定位的可信适配边界、剩余浏览器和目标容量。涉及删除保留期先明确策略，不擅自删数据。
3. 取得目标系统/规模/域名条件后执行 R07/R08、DNS/TLS、恢复和压力/防刷。
4. 按用户要求最后接聚合支付，完整实现 A33-A39/A48、R06、U10-U12；微信/支付宝两种方式均须验。
5. 全部要求有足够证据后才签 M7/M8。静态、模拟或一次本机计时不能替代缺失的真实门槛。

本轮 Docker 仅本地临时合成卷断网演练，没有执行生产迁移、真实数据/文件
删除、真实网盘调用、支付、域名变更、目标部署、commit/push 或创建定时
任务。未确认规则保持待确认。
