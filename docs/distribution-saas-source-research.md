# 代理分销与一键开店：开源模块选型及源码复用清单

调研日期：2026-10-19  
状态：源码调研完成，实施待确认；本文件不代表任何候选已经接入或通过业务验收。  
项目位置：`<PROJECT_ROOT>`  
配套文档：[代理分销升级开发手册](<PROJECT_ROOT>)。业务规则、接口与验收以该手册为基线，本文件补充外部源码来源和复用边界。

## 1. 结论与推荐组合

本轮找到了支付、Flask 工作空间权限、分站管理界面、自动 HTTPS、额度消费和账本模块的实际源码。**尚未找到经源码核查、同时满足本项目全部代理网盘分销规则的可直接接入成品。** 这不等于断言其他仓库中不存在实现。

推荐保留现有 Flask、原生 sqlite3、Jinja/JavaScript、三个前台主题和多网盘客户端，分模块复用，不整体换成其他 SaaS 模板。

| 模块 | 推荐处理 | 仍需自行完成的部分 |
| --- | --- | --- |
| 微信支付 | 直连商户条件具备时，评估引入 `wechatpayv3` SDK | 本地订单、身份/金额校验、积分入账、回调幂等、主动查单与对账 |
| 支付宝支付 | 直连商户条件具备时，评估引入支付宝官方 Python SDK | 支付适配层、通知验签入口、订单状态机、入账与退款策略 |
| 代理开店和权限 | 移植 ReadyKit 中部分服务模式及隔离测试思路 | 注册与店铺/钱包/域名的原子创建、Host 路由、现有 SQL 查询隔离 |
| 自有域名 HTTPS | Caddy 可作为候选基础设施组件 | 域名归属验证、平台域名登记、授权端点、解绑与接管防护 |
| 积分与冻结结算 | 参考账本源码，按本项目事务边界实现 | 逐次交付计费、冻结/扣款/解冻、崩溃恢复、并发防超扣 |
| 分站域名管理页面 | 参考 Nexior 的页面状态及 现在API 操作结构 | 用现有模板实现页面，并提供本项目自己的真实后端 |
| 网盘代理出链和兜底 | 沿用当前网盘客户端和出链基础 | 账号及缓存归属隔离、显式 MAIN 回退、连续 7 天不足提示 |

支付渠道尚未确定。聚合支付渠道与官方直连商户并非同一接口；收到渠道规范后，可能改用其专属适配器。现在不能把两个官方协议 SDK 等同于“微信/支付宝自动充值已经可用”。

## 2. 核查方法与可信边界

- 使用公开仓库、固定提交源码、仓库许可证和官方文档核查，不采用仅有下载广告或收费源码介绍的来源作为可搬运依据。
- 对核心候选检查目录树、关键实现和许可证；对部分候选同时阅读测试代码。没有宣称完整审计其全部仓库。
- 下文的提交 SHA 是源码证据快照，不是生产版本推荐，也不等于已发布到 PyPI 或已构建成稳定镜像。
- 维护日期采用所核查默认分支提交的日期，不使用仓库 `pushed_at` 冒充代码提交日期；近期提交不证明质量或安全性。
- 本轮没有安装 SDK、运行候选源码、启动候选服务、执行迁移、请求真实支付或调用网盘账号。兼容性、性能和线上可用性均待测试。
- 外部源码仅在线或在内存中阅读，未将第三方实现复制进本项目。本文是调查资料，不是源码导入记录。

### 复用级别

| 标记 | 含义 |
| --- | --- |
| A：依赖候选 | 可以评估按包或独立服务引入；不是复制即用，也不是已经批准安装 |
| B：选择性移植 | 许可有明确依据，但要改造框架、持久化或权限边界 |
| C：参考 | 只借鉴模型、交互或测试；不建议首版直接承担关键业务 |
| D：不进入默认搬运清单 | 许可条件、来源完整性或技术成本不符合当前默认方案 |

## 3. 候选版本清单

日期为对应提交的 UTC 日期。后续切换版本必须重查源码、许可、依赖和变更记录。

| 编号 | 仓库 | 核查提交 SHA | 提交日期 | 技术栈 | 级别 |
| --- | --- | --- | --- | --- | --- |
| S01 | [minibear2021/wechatpayv3](https://github.com/minibear2021/wechatpayv3) | `5544174bf52602510dd949def23be76c54b8853b` | 2026-09-11 | Python | A |
| S02 | [alipay/alipay-sdk-python-all](https://github.com/alipay/alipay-sdk-python-all) | `40ebb5e37f6f167635ee814b79772f6b46af990b` | 2026-10-10 | Python，支付宝官方仓库 | A |
| S03 | [level09/readykit](https://github.com/level09/readykit) | `5e52dbcbb51aedff3bfaf2e04131d86168a873ad` | 2026-10-18 | Flask、SQLAlchemy 等 | B |
| S04 | [caddyserver/caddy](https://github.com/caddyserver/caddy) | `719db53e946181dd10a9aae36721c3251f7f8dc1` | 2026-10-17 | Go，独立 Web 服务 | A，部署候选 |
| S05 | [markinkus/neocore-ledger](https://github.com/markinkus/neocore-ledger) | `143e50b42b1cc0719826d9e66d4f0cbebdbea48c` | 2026-03-05 | Python、sqlite3 | C，部分内容可另评估移植 |
| S06 | [songquanpeng/one-api](https://github.com/songquanpeng/one-api) | `8df4a2670b98266bd287c698243fff327d9748cf` | 2025-02-21 | Go、GORM，另有前端 | C |
| S07 | [AceDataCloud/Nexior](https://github.com/AceDataCloud/Nexior) | `9d4caf84e7ae0c80d6a052a2af66fc494d445840` | 2026-10-18 | Vue、TypeScript | C，交互与契约参考 |
| S08 | [django-oscar/django-oscar-accounts](https://github.com/django-oscar/django-oscar-accounts) | `bd2ec462d5800746215c6f7104dd1ebbc2e233e1` | 2022-07-08 | Python、Django ORM | C，账务模型参考 |

## 4. 支付模块：优先候选与缺口

### S01. 微信支付 v3 Python SDK

许可：[MIT LICENSE](https://github.com/minibear2021/wechatpayv3/blob/5544174bf52602510dd949def23be76c54b8853b/LICENSE)。这是社区 SDK，不应称为微信官方 Python SDK。

| 已核查源码 | 可复用内容 | 不包含的本项目业务 |
| --- | --- | --- |
| [wechatpayv3/transaction.py](https://github.com/minibear2021/wechatpayv3/blob/5544174bf52602510dd949def23be76c54b8853b/wechatpayv3/transaction.py) | 下单、关单、交易查询、退款及退款查询接口封装 | 代理充值订单、兑换比例、积分账本 |
| [wechatpayv3/core.py](https://github.com/minibear2021/wechatpayv3/blob/5544174bf52602510dd949def23be76c54b8853b/wechatpayv3/core.py#L189) | 回调验签、资源解密，`callback` 返回解析结果 | 本地订单真实性与状态检查、只入账一次 |
| [examples/server/examples.py](https://github.com/minibear2021/wechatpayv3/blob/5544174bf52602510dd949def23be76c54b8853b/examples/server/examples.py#L255) | Flask 接收通知的接线示例 | 示例第 272 行仍是业务处理 TODO；不能直接作为充值成品 |

接入建议：使用受控 SDK 依赖，不把示例服务器整体搬入 `app.py`。支付通知由本项目路由接收，验证成功后交给统一的订单与账本服务。

需要新增的本项目逻辑：核对商户/应用、订单号、交易状态、币种和金额；必要时主动查单；只允许合法状态迁移；充值确认、账本写入与恢复欠费状态应在可恢复的事务流程内完成。重复通知返回既有结果，不能再次加积分。通知原文和付款人信息不能无节制进入普通日志。

验证门槛：真实签名样本、签名失败、重复通知、金额不符、查单超时、入账事务失败、响应丢失后重试。只有商户能力和真实回调联调完成后，才能验收自动充值。

### S02. 支付宝官方 Python SDK

许可：[Apache-2.0 LICENSE](https://github.com/alipay/alipay-sdk-python-all/blob/40ebb5e37f6f167635ee814b79772f6b46af990b/LICENSE)。

| 已核查源码 | 可复用内容 |
| --- | --- |
| [DefaultAlipayClient.py](https://github.com/alipay/alipay-sdk-python-all/blob/40ebb5e37f6f167635ee814b79772f6b46af990b/alipay/aop/api/DefaultAlipayClient.py) | API 请求、签名与响应处理基础 |
| [SignatureUtils.py](https://github.com/alipay/alipay-sdk-python-all/blob/40ebb5e37f6f167635ee814b79772f6b46af990b/alipay/aop/api/util/SignatureUtils.py) | 签名和验签底层函数；`sign_with_rsa2` 使用 SHA-256 |
| [AlipayTradePrecreateRequest.py](https://github.com/alipay/alipay-sdk-python-all/blob/40ebb5e37f6f167635ee814b79772f6b46af990b/alipay/aop/api/request/AlipayTradePrecreateRequest.py) | 预创建交易请求 |
| [AlipayTradeQueryRequest.py](https://github.com/alipay/alipay-sdk-python-all/blob/40ebb5e37f6f167635ee814b79772f6b46af990b/alipay/aop/api/request/AlipayTradeQueryRequest.py) | 主动查单 |
| [AlipayTradeRefundRequest.py](https://github.com/alipay/alipay-sdk-python-all/blob/40ebb5e37f6f167635ee814b79772f6b46af990b/alipay/aop/api/request/AlipayTradeRefundRequest.py) | 退款请求；不等于本项目已决定开放自助退款 |

接入建议：按官方 SDK 使用方式调用，项目自己的支付适配器负责通知规范化、订单校验和状态机。不能只复制一个验签函数，就认为 HTTP 通知入口已经安全。

通知参数的签名字段处理、编码及算法限制需要按所选支付产品官方协议实现和验证；同时校验应用、收款身份、订单、金额和交易状态。同步跳转到“支付成功”页面不是积分入账凭证。采用项目统一订单服务，避免支付宝和微信分别实现两套余额修改逻辑。

首版支付形态要与商户签约能力匹配。桌面扫码、手机浏览器和微信内访问不能仅凭 SDK 中存在相关方法，就默认该商户都已获准使用。

## 5. 多租户与一键开店：选择性移植

### S03. ReadyKit 的 Flask 工作空间服务

许可：[MIT LICENSE](https://github.com/level09/readykit/blob/5e52dbcbb51aedff3bfaf2e04131d86168a873ad/LICENSE)。

| 已核查源码 | 值得复用的结构 |
| --- | --- |
| [enferno/services/workspace.py](https://github.com/level09/readykit/blob/5e52dbcbb51aedff3bfaf2e04131d86168a873ad/enferno/services/workspace.py) | `create_workspace`、`require_workspace_access`、`workspace_query`、`WorkspaceScoped.get_by_id` |
| [enferno/user/models.py](https://github.com/level09/readykit/blob/5e52dbcbb51aedff3bfaf2e04131d86168a873ad/enferno/user/models.py#L247) | 工作空间、所属用户、成员关系、唯一 slug |
| [tests/test_workspace_isolation.py](https://github.com/level09/readykit/blob/5e52dbcbb51aedff3bfaf2e04131d86168a873ad/tests/test_workspace_isolation.py) | 越权记录 ID、权限撤销、伪造工作空间字段、缺少上下文等测试场景 |
| [enferno/app.py](https://github.com/level09/readykit/blob/5e52dbcbb51aedff3bfaf2e04131d86168a873ad/enferno/app.py#L54) | 登录/退出时清理工作空间上下文的处理 |

边界：这是工作空间服务，不是本项目完整代理注册、域名开通和钱包业务。其持久化及认证依赖 SQLAlchemy、Flask-Security 等；项目的 PostgreSQL 相关锁不能照搬到 sqlite3。其 [billing.py](https://github.com/level09/readykit/blob/5e52dbcbb51aedff3bfaf2e04131d86168a873ad/enferno/services/billing.py) 面向 Stripe/Chargebee 订阅，也不是中国支付积分充值模块。

移植建议：保留“先验证身份与对象归属，再建立请求上下文”的顺序，把查询范围模式落实到现有 sqlite3 DAO。代理只能管理自己的网盘账号、联系方式及必要自助设置，不能照搬模板中的任意成员邀请、工作空间改名或付费套餐权限。

本项目特有要求：访客店铺来自已验证 Host；代理身份来自有效会话；网盘账号、缓存及领取对象必须再次验证归属。客户端传入的 `tenant_id` 不能成为权威来源。后台任务显式携带并校验租户，不依赖浏览器 Session。

## 6. 域名和证书：基础设施候选

### S04. Caddy 自动 HTTPS 与证书授权

许可：[Apache-2.0 LICENSE](https://github.com/caddyserver/caddy/blob/719db53e946181dd10a9aae36721c3251f7f8dc1/LICENSE)。

已核查 [modules/caddytls/ondemand.go](https://github.com/caddyserver/caddy/blob/719db53e946181dd10a9aae36721c3251f7f8dc1/modules/caddytls/ondemand.go)：HTTP permission 模块向配置端点提交待签域名，并根据响应决定是否允许证书；旧 JSON `ask` 字段在该快照已标记弃用，不能无版本区分照抄历史配置。

官方依据：[自动 HTTPS 与按需 TLS](https://caddyserver.com/docs/automatic-https#on-demand-tls)、[HTTP permission 模块](https://caddyserver.com/docs/json/apps/tls/automation/on_demand/permission/http/)。按需 TLS 必须受限；泛域名证书与单个自有域名证书的挑战方式也应分别配置。

接入建议：将其作为反向代理/证书服务评估，不将 Go 证书实现移植进 Flask；也不在当前阶段擅自替换已有部署方式。最终选择以服务器、DNS 服务商和现有代理设施为准。

本项目需要自行维护：域名标准化、唯一绑定、TXT 归属令牌、DNS 指向检查、证书申请状态、过期/解绑处理和未知 Host 拒绝策略。证书授权端点只对已验证且允许签发的域名返回允许，不能把“任意域名能解析到服务器”视为合法绑定。

验证门槛：先使用测试 CA；测试未验证域名拒签、重复绑定拒绝、归属撤销、DNS 改动、续期失败、权限端点不可用、未知 Host 和可信代理头配置。管理 API 和证书私钥不能对公网裸露。

## 7. 积分账本：可参考但不能原样承担扣费

### S05. NeoCore Ledger

许可：[MIT LICENSE](https://github.com/markinkus/neocore-ledger/blob/143e50b42b1cc0719826d9e66d4f0cbebdbea48c/LICENSE)。

| 已核查源码 | 可参考内容 |
| --- | --- |
| [neocore/ledger/engine.py](https://github.com/markinkus/neocore-ledger/blob/143e50b42b1cc0719826d9e66d4f0cbebdbea48c/neocore/ledger/engine.py) | 过账、交易幂等键、余额与账单查询 |
| [neocore/ledger/store.py](https://github.com/markinkus/neocore-ledger/blob/143e50b42b1cc0719826d9e66d4f0cbebdbea48c/neocore/ledger/store.py) | SQLite 存储、唯一幂等记录、追加流水与防更新/删除触发器 |
| [neocore/ledger/models.py](https://github.com/markinkus/neocore-ledger/blob/143e50b42b1cc0719826d9e66d4f0cbebdbea48c/neocore/ledger/models.py#L78) | 交易借贷平衡与分录关联校验 |
| [neocore/money.py](https://github.com/markinkus/neocore-ledger/blob/143e50b42b1cc0719826d9e66d4f0cbebdbea48c/neocore/money.py) | Decimal 金额对象与舍入边界 |
| [tests/test_invariants.py](https://github.com/markinkus/neocore-ledger/blob/143e50b42b1cc0719826d9e66d4f0cbebdbea48c/tests/test_invariants.py) | 平衡、币种、透支和幂等规则测试思路 |

静态发现的关键限制：

1. `engine.py` 中先查询余额并检查，再调用 `append_transaction`；`store.py` 的 `BEGIN IMMEDIATE` 才在写入方法内开始。**据此推断**，不同领取请求可能同时通过余额检查，之后依次写入。写入串行不等于余额检查与扣款原子，尚未运行并发复现。
2. `post` 命中幂等键时直接返回原交易，未在该入口核对新的请求内容是否一致。本项目需绑定租户、业务类型、对象和请求摘要，不能只判断字符串存在。
3. 该模块不包含网盘交付、积分冻结生命周期、支付订单、代理权限或欠费回退。账务模型也不能未经映射就等同于代理可用积分。

建议只选择性复用模型和测试思想。正式扣费使用整数积分，人民币使用整数分；价格快照与兑换比例另行保存。余额条件更新、冻结与分录在同一个短数据库事务中完成，网络转存放在事务外。多进程与崩溃恢复测试通过前，不将其称为生产可用钱包。

### S06. One API 的额度消费与退回

许可：[MIT LICENSE](https://github.com/songquanpeng/one-api/blob/8df4a2670b98266bd287c698243fff327d9748cf/LICENSE)。

已核查 [relay/billing/billing.go](https://github.com/songquanpeng/one-api/blob/8df4a2670b98266bd287c698243fff327d9748cf/relay/billing/billing.go) 的预扣退回、后续消费和日志；[model/redemption.go](https://github.com/songquanpeng/one-api/blob/8df4a2670b98266bd287c698243fff327d9748cf/model/redemption.go) 的兑换码加额度；[docs/API.md](https://github.com/songquanpeng/one-api/blob/8df4a2670b98266bd287c698243fff327d9748cf/docs/API.md) 明确该版本本身不直接支持支付，可由扩展调用额度充值接口。

可参考“预扣、失败退回、消费记录”的拆分，不直接移植 Go/GORM 代码。其异步退款式退回与本项目的持久化恢复要求不同；额度日志也不能代替完整账本。本轮没有对整个项目作资金安全审计。

### S08. Django Oscar Accounts 的双向分录

许可：[BSD-3-Clause LICENSE](https://github.com/django-oscar/django-oscar-accounts/blob/bd2ec462d5800746215c6f7104dd1ebbc2e233e1/LICENSE)。

已核查 [abstract_models.py](https://github.com/django-oscar/django-oscar-accounts/blob/bd2ec462d5800746215c6f7104dd1ebbc2e233e1/src/oscar_accounts/abstract_models.py#L278) 和 [facade.py](https://github.com/django-oscar/django-oscar-accounts/blob/bd2ec462d5800746215c6f7104dd1ebbc2e233e1/src/oscar_accounts/facade.py)。可以参考一笔转账关联双方分录、保留审计元数据的模型。

该快照年代较早且依赖 Django ORM，不作为首版依赖，不迁移现有 Flask 技术栈来适配它。模型中的 `transaction.atomic` 也不自动证明本项目的余额竞争已经解决。

## 8. 分站页面：有前端，不能误认成完整后端

### S07. Nexior 分站与自有域名管理

许可：[MIT LICENSE](https://github.com/AceDataCloud/Nexior/blob/9d4caf84e7ae0c80d6a052a2af66fc494d445840/LICENSE)。

| 已核查源码 | 可参考内容 |
| --- | --- |
| [src/components/setting/Subsite.vue](https://github.com/AceDataCloud/Nexior/blob/9d4caf84e7ae0c80d6a052a2af66fc494d445840/src/components/setting/Subsite.vue) | 创建分站、默认子域名、绑定域名状态和入口选择 |
| [src/components/setting/CustomDomain.vue](https://github.com/AceDataCloud/Nexior/blob/9d4caf84e7ae0c80d6a052a2af66fc494d445840/src/components/setting/CustomDomain.vue) | 域名添加、验证、失败原因、加载/重试和 DNS 指引展示 |
| [src/operators/site_domain.ts](https://github.com/AceDataCloud/Nexior/blob/9d4caf84e7ae0c80d6a052a2af66fc494d445840/src/operators/site_domain.ts) | `site-domains` 的列表、创建、验证和删除客户端调用 |

重要限制：目录树与上述调用表明，这是前端实现；`CustomDomain.vue` 注释中的 `PlatformBackend` 校验器不在当前仓库提供的这条业务链内。本轮未找到对应完整业务后端源码，不能说复制页面就具备 DNS 验证、证书签发或安全授权。

建议参考交互和错误状态，用现有 Jinja/JavaScript 重建必要页面。不要为了复制单页引入 Vue、Element Plus 和其平台组件，也不要搬入对方 API 地址、遥测、品牌、用户额度或外部托管服务依赖。

代理默认子域名和店铺外观仍由总站控制。参考项目中允许的配置项，不会自动成为本项目允许代理修改的权限。

## 9. 不进入默认搬运清单的来源

| 来源 | 核查结论 | 当前处理 |
| --- | --- | --- |
| [QuantumNous/new-api](https://github.com/QuantumNous/new-api/tree/058c8231b68c51ee02abee15befcd720fee9f4a2) | [LICENSE](https://github.com/QuantumNous/new-api/blob/058c8231b68c51ee02abee15befcd720fee9f4a2/LICENSE) 为 AGPLv3；[NOTICE](https://github.com/QuantumNous/new-api/blob/058c8231b68c51ee02abee15befcd720fee9f4a2/NOTICE) 另写有显著署名与可见原项目链接保留要求 | 不默认复制。若考虑引入，先评估对应源码提供、署名和组合分发义务；商业使用与可删除署名不是一回事 |
| [vercel/platforms](https://github.com/vercel/platforms) | 核查快照 `ec12e65709c8263dd3462c4d33261851b8a3157d` 未找到明确的根 LICENSE；不能把旧介绍里的 MIT 字样当成该快照的完整许可依据 | 不列入源码搬运清单；重新取得明确版本授权后再评估 |
| [Flask-Tenants/flask-tenants](https://github.com/Flask-Tenants/flask-tenants) | 本轮公开 API 请求返回 404，无法核查具体实现与许可 | 不推荐依赖无法核实的仓库；404 也不能证明项目永久不存在 |
| 宣称“分站/分销”的收费下载、无明确许可的公开仓库 | 公开可读不等于允许复制，介绍页也不证明后台链路存在 | 未取得代码和许可前，不作可复用承诺 |

检索也出现大量网盘目录索引、文件上传管理和推广教程。它们与“代理自有网盘账号出链、交付积分计费”不是同一业务，没有仅因名称含“网盘”而推荐整体替换当前项目。

## 10. 与已确认业务规则逐项对照

“有基础”不等于候选已实现本规则。下表右侧均是本项目待实施工作。

| 已确认规则 | 候选能提供什么 | 本项目仍需实现 |
| --- | --- | --- |
| D01：代理链接每次交付扣 1 分，复用也扣 | 账本与额度消费参考 | 新领取 ID、持久化交付、按交付结算；同一请求重试不重复扣，新领取可再次扣 |
| D02：1 元等于 100 积分，后续可改 | 支付 SDK 提供金额字段 | 兑换比例版本、订单快照、独立领取单价；不改写历史订单 |
| D03：积分不足立即走总站账号 | 无完整对应模块 | 显式选择 MAIN 的账号与缓存，不能继续交付旧代理缓存，不扣代理积分 |
| D04：连续 7 天不足提示主站，充值后恢复 | 无完整对应模块 | 不足状态时间、主站入口提示、满足余额后的恢复；不是强制跳站 |
| D05：仅总站直属代理 | 通用权限模块提供基础 | 禁止发展下级；不引入多级返佣、提现或团队分润 |
| D06：自行注册立即开店 | ReadyKit 提供工作空间创建模式 | 身份、店铺、钱包、默认域名原子创建和重复注册防护 |
| D07：微信与支付宝自动充值 | 两个 SDK 提供协议能力 | 统一订单、验签、查单、幂等入账、对账、异常恢复及商户实测 |
| D08：默认子域名及自有域名 | 分站页面参考与证书服务 | Host 映射、归属验证、唯一绑定、启停/解绑、DNS 与生产环境配置 |
| D09：代理配置网盘账号和联系方式，外观统一 | 权限模式与页面交互 | 服务端字段白名单，禁止代理改总站策略、外观或他人配置 |
| D10：代理账号失效等情况总站兜底 | 当前项目已有网盘客户端 | 归属隔离与明确回退链，失败释放冻结，不收代理交付费用 |
| D11：总站也失败返回原链，前台不额外标注 | 当前项目存在原链回退基础 | 内部记录真实来源，原链不扣代理分；已知失效资源不能伪报成功 |

网盘拉新实际收益仍以网盘平台确认记录为准。积分支付、链接领取和拉新佣金是三种不同记录，不能根据领取次数直接声称代理已经赚到钱。

## 11. 建议接入架构

下图是待实施的职责关系，不是当前代码结构已发生变化。

```mermaid
flowchart TD
    Host[已登记域名] --> Tenant[本项目 Host 解析与租户授权]
    Visitor[访客领取操作] --> Tenant
    Tenant --> Delivery[本项目统一领取服务]
    Delivery --> Wallet[本项目冻结与结算账本]
    Delivery --> Policy[代理或 MAIN 出链决策]
    Policy --> Existing[保留现有网盘客户端与转存能力]
    Existing --> OwnedCache[带归属的分享与缓存]
    OwnedCache --> Delivery
    Delivery --> Output[持久化交付结果并返回]
    SDK[微信或支付宝 SDK] --> Payment[本项目支付订单服务]
    Payment --> Wallet
    Domain[本项目域名登记与归属验证] --> Permission[内部证书授权端点]
    Permission --> TLS[可选 Caddy 证书服务]
```

`request_tenant_id` 表示访问哪家店，`beneficiary_tenant_id` 表示最终网盘链接归谁，`payer_tenant_id` 表示实际扣谁的积分。总站兜底时仍需保留访问店铺归因，但不能把 MAIN 链接误记为代理收费交付。

不能把整个云盘网络操作包在 SQLite 写锁中。外部 SDK 或客户端的异常，也不能直接越过领域服务去修改余额。可复用模块只承担自身职责，最终业务事务与权限由本项目统一控制。

## 12. 源码到本项目的适配位置

以下路径相对于本文开头的项目位置。“建议新增”不是现有已完成模块；具体拆分沿用开发手册第 17 节，不为凑目录创建空文件。

| 来源/规则 | 建议适配位置 | 复用方式 | 对原功能的保护要求 |
| --- | --- | --- | --- |
| ReadyKit 权限与创建模式 | 建议新增 `src/models/tenant_context.py`、`src/services/tenant_service.py`、`src/db/tenants.py` | 按现有 sqlite3 和认证方式选择性移植 | 保留总站管理员入口，不共享总站管理员身份 |
| 两个支付 SDK | 建议新增 `src/services/payments/base.py` 及所选渠道适配器 | 依赖调用，不直接复制整个 SDK 到业务目录 | 密钥不进入前端或普通系统配置响应 |
| 充值统一入账 | 建议新增 `src/services/payment_service.py`、`src/db/recharge_orders.py`、`src/routes/payment_routes.py` | 本项目自研领域流程 | 支付成功判定与积分入账不能散落在页面和回调中 |
| 账本参考 | 建议新增 `src/db/wallets.py`、`src/services/billing_service.py` | 按本项目事务要求实现 | 普通日志清理不删除账本；重复回调不重复充值 |
| 逐次领取 | 建议新增 `src/services/delivery_service.py`、`src/db/deliveries.py`、`src/db/transfer_jobs.py` | 本项目自研 | 缓存复用与领取收费解耦；后台恢复不会重复扣费 |
| 账号与缓存归属 | 已有 `src/services/account_pool_manager.py`、`src/pan_operator.py`、`src/db/temp_shares.py`、`src/services/temp_share_service.py` | 最小增量改造 | 保留原协议客户端、主站旧模式及补偿能力 |
| 域名映射 | `app.py`；建议新增 `src/services/domain_service.py` | 自研绑定与验证，可对接 Caddy | 未知 Host 不默认归 MAIN；不影响合法主站访问 |
| Nexior 交互参考 | 建议新增 `templates/agent/` 和对应页面脚本 | 用现有模板重建必要操作，不引入其完整前端栈 | 外观由总站控制，不复制外部 API 和遥测 |
| 三主题领取 | 已有 `themes/classic`、`themes/aurora`、`themes/cinema`；建议统一领取脚本 | 统一契约，逐个主题接入 | 复制、跳转、二维码和副页面均不绕过计费策略 |
| 数据约束与兼容迁移 | 已有 `schema_sqlite.sql`、`src/db/connection.py`；建议独立迁移 | 审批后增量迁移 | 旧数据归 MAIN，保留 ID，迁移失败可恢复 |

## 13. 许可与源码导入要求

本节是根据本轮许可文本制定的工程清单，不替代针对具体组合与分发方式的法律判断。

| 情况 | 后续导入时的要求 |
| --- | --- |
| MIT 源码或实质部分 | 保留对应版权及许可文本，记录来源与提交；不能统一改成“全部自主原创” |
| Apache-2.0 | 保留许可证及适用通知；如上游包含需保留的 NOTICE，随适用分发保留；修改文件应标明变更 |
| BSD-3-Clause | 按条款保留版权、条件及免责声明；不得擅自用原作者名义背书 |
| AGPLv3 与附加通知 | 单独评估网络交互、修改版本源码提供、版权及署名要求；不假设拆文件或换名字即可免除义务 |
| 未查到明确许可 | 不默认复制、分发或作白标源码，先核实授权 |
| 图片、Logo、字体、第三方依赖 | 单独核对授权，不能只看仓库根许可证就假定全部同许可 |

原项目 [LICENSE](<PROJECT_ROOT>) 中的版权和许可需要保留。白标 UI、作者署名、代码许可、第三方商标是不同事项，不能一并删除。

若后续批准导入，为每个模块登记：仓库与上游作者、完整提交 SHA、原始路径、取得日期、许可证与 NOTICE、依赖、改动点、项目内去向和测试结果。采用包依赖时还要核对发布包与审查代码的一致性；采用二进制服务时核对稳定版本、来源与摘要。

## 14. 审批后的实施顺序与验证门槛

本节仅为建议顺序，不代表已经获得修改代码、依赖或数据库的许可。

| 阶段 | 工作 | 必须通过的门槛 |
| --- | --- | --- |
| 0 | 确认候选、复用方式、许可记录与实施范围 | 业务规则不变；不整体替换框架；保留现有未提交改动 |
| 1 | 租户身份、MAIN 兼容迁移、开店与账号隔离 | A/B/MAIN 不越权；注册重试不重复建店；旧主站功能可回归 |
| 2 | 统一领取、任务、归属缓存、积分冻结结算和回退 | 余额 1 分并发领取至多一笔代理收费成功；缓存新领取仍计费；重试不重复扣；失败可恢复 |
| 3 | 支付适配器、订单、通知、查单与对账 | 验签失败不入账；金额/身份不符拒绝；重复通知只加一次；支付成功后欠费恢复正确 |
| 4 | 子域名、自有域名、证书与代理管理界面 | 未验证域名不能启用；域名不可重复占用；解绑安全；证书失败与重试可观测 |
| 5 | 三主题、权限、故障和容量回归 | 旧 API、搜索、转存、清理、管理员登录无退化；租户隔离与账务压力测试通过 |

财务关键补充场景：相同幂等键不同金额/租户必须冲突；网络结果成功但返回丢失后可取回同一交付；同一缓存产生两次独立领取应扣两次；相同原链由不同租户生成的链接不得串用；MAIN 与原链回退不扣代理积分；扣费失败不能继续泄露代理链接。

连续 7 天不足测试使用可控时钟覆盖跨日、无访问、充值不足、充值足够及冻结占用变化。充值到账但账号仍失效时，仍按 D10 执行账号回退，不把余额恢复等同于账号恢复。

SDK 验证先用脱敏样本和隔离测试库，再用沙箱或渠道允许的测试方式。真实商户和真实域名联调需要额外准备；本轮未执行。禁止用生产钱包、真实扣费或真实网盘写操作代替安全测试。

## 15. 仍待落实与停止边界

需要后续共同落实的上线条件仍为：代理与访问规模、服务器、主域名/DNS、支付商户或渠道。用户此前已确认这些可以待定，本轮不重复要求提供，也不需要在聊天中发送密码、私钥或 APIv3 密钥。

**当前可确认：源码候选及适配方向已明确；支付 SDK 最适合按依赖复用，租户权限适合选择性移植，账本与域名页面需按边界改造。**

**当前不可确认：所有代理功能已开发、支付已可收款、自动开店已上线、积分并发安全已验证、网盘拉新收益已接通。**

本轮仅新增这份调研文档，没有改动业务代码、依赖、数据库、部署配置或现有开发手册，也没有提交、推送或发布。下一步须经确认，才进入源码提取、适配实现与验证。
