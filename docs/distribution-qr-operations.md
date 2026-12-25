# 网盘账号扫码授权

当前阿里实现固定使用官方网页配置的PDS账号端点
`https://pdsapi.aliyundrive.com/v2/account/token`，JSON包含
`refresh_token`与`grant_type=refresh_token`，带官方网页请求头。
旧 `api.aliyundrive.com/v2/account/token` 实测连接重置，旧
`/token/refresh` 对此次扫码票据返回拒绝，已从QR授权白名单移除。
没有自动遍历端点或在未知兑换响应后重试票据。诊断仅记录固定阶段、
异常类型、HTTP状态与白名单错误代码，不记录官方响应原文或凭证。
5091和5092均通过真机绑定。5092还验证了凭证轮换和810字节公开文件转存，
分享创建失败。5093复用已转存文件验证一次一天分享，结果见
`output/aliyun-qr-20261105/live-share-only-r2/verification.json`。

2026-11-05后续：阿里原生网页扫码已通过真机绑定。官方确认票据含中文时
可使用GB18030，已增加严格UTF-8/GB18030兼容并以反例及真机复验。
5087临时库一条有效绑定、临时密文清除，独立文件测试5088仍在验收，
见 `output/aliyun-qr-20261105/README.md`。不得把绑定成功代替转存/分享通过。

2026-11-05 续修。扫码入口支持独立启用夸克、UC及阿里云盘。夸克和UC已通过真机扫码、身份及容量核实、用户确认后的加密绑定，以及选定公开文件的转存分享协议链路。UC两次独立授权的账号身份相同，匿名API和官方分享页均核对一份242字节文本，官方返回一天到期时间。证据见 `output/uc-qr-20261104/`。阿里新增扫码实现及专项通过，真实扫码和文件链路继续验收，见 `output/aliyun-qr-20261105/`。其余平台保留手动凭证。

UC 真机扫码后已实际收到官方登录票据，原版本在比对账号标识时拒绝绑定。UC 网页把扫码票据交给网盘的 `/account/info`，再用登录会话读取账号资料。当前实现先清除扫码会话的旧 Cookie，再交换票据，以登录后的网盘账号标识为准。票据交换若返回网盘账号标识，也须与登录后资料一致。成功交换、明确的网盘账号标识、容量验证及用户确认均为绑定条件。[UC 网页登录代码](https://g.alicdn.com/code/npm/@ali/uc-pegasus-source-project-uc-cloud-drive-login-static-page/1.1.11/pages/index/index_bootstrap.24cedd.js)。

本轮真机已确认官方轮询返回登录票据；旧实现随后因网页账号响应不含 `uid/user_id` 而拒绝绑定。此前把 `/1/clouddrive/config` 当作身份备用来源的合成分支不符合这次实际响应，已移除。当前修补识别官方认证响应**新签发**的 `__uid`：不从恢复的 Cookie jar、昵称、`mobilekps` 或认证 Cookie 摘要推算身份；与显式身份、后续签发身份冲突时拒绝绑定，仍须通过身份响应、完整凭证及网盘容量认证。本次真机已通过身份/容量核实、用户本人确认绑定和刷新保留一个有效账号，临时授权密文已清除；跨授权身份稳定性与真实文件操作仍待验收。脱敏结果见 `output/quark-resume-20261104/live-auth-bound.json`。

Cookie 字段名校验按 RFC 6265 的 HTTP token 规则兼容合法标点，仍拒绝分隔符、控制字符、非法域、超长值和冲突。错误提示区分官方拒绝、网络失败、格式和身份验证失败；可选本地诊断只记录固定阶段布尔值/类型，不记录票据、Cookie、编号或响应原文。容量认证要求成功状态，不能用另一个字段的成功值覆盖错误状态。

同日后续文件验收已通过：另建限定范围的5072服务，由用户本人再次扫码
确认绑定；两次独立授权的provider_subject一致，仅保存比较布尔值。
当前账号租约、加密凭证库及夸克适配器实际创建专用目录、复制一份公开
version-info.txt（1232字节）、生成一天分享，匿名接收端和官方分享页
均核对只有该文本。旧5059仍保持授权专用限制，未提取其内存密钥或搬运
凭证。详见 `output/quark-live-transfer-20261104/README.md`。

UC 单文件验收复用 `scripts/run_quark_live_acceptance.py`，指定 `--provider uc`。
它使用现有账号租约、加密凭证库、UC 请求及任务轮询方法，限定转存作者公开
分享中的一份 242 字节说明文本，目标为随机新建目录，分享请求设置一天有效。
生成分享后，由空白会话核对文件编号、名称和大小。该检查覆盖选定文件的
协议链路，业务领取、结算和完整 `UcPanClient.store` 流程另行验收。
来源是 [作者仓库提供的 UC 分享](https://github.com/AI-wuji/wuji-AIMotionComic-PromptSet)。

## 源码选择

| 项目 | 观察与许可 | 采用情况 |
| --- | --- | --- |
| [quarkdownloaderpro](https://github.com/OP404OP/quarkdownloaderpro) | MIT，含 token、轮询、ticket 换 Cookie 和补全 __puus | 固定提交，适配选定协议代码；不搬下载器或桌面框架 |
| [QuarkPanTool](https://github.com/ihmily/QuarkPanTool) | Apache-2.0，登录依赖服务器浏览器，选定文件还存在 eval 读取 Cookie | 不采用该登录实现，不引入服务器浏览器 |
| [quark-auto-save](https://github.com/Cp0204/quark-auto-save) | AGPL-3.0 | 未复制，避免未经确认引入新的许可证义务 |
| [OpenList](https://github.com/OpenListTeam/OpenList) | AGPL-3.0，提供更多驱动和部分不同权限的开放授权 | 未复制，不把开放平台 token 当作原 Cookie 客户端的等价凭证 |
| [quark-drive](https://github.com/imeiming/quark-drive) | 本轮未识别到仓库许可证 | 未复制 |

选定提交为 `10ba69cc7c05c59982147049a811ac3777a83f3a`。文件 SHA-256、改动和版权保留见 `upstream-reuse-manifest.md`、`THIRD-PARTY-NOTICES.md` 和 `src/vendor/quark_qr_protocol/LICENSE`。本轮没有安装新依赖。

2026-11-04 协议交叉核对：[boxplayer 固定 auth.ts](https://github.com/gaozhangmin/boxplayer/blob/a354105fbe87dfdc310d7876b05a34c4cfd1c05b/src/quark/auth.ts) 使用 `__uid` 作为显式账号编号缺失时的来源；这里只借鉴字段含义，没有复制该实现。它的其他 Cookie/哈希备用编号、第三方二维码图片与宽松校验未采用。本地实现额外要求 UID 由本次官方认证响应新签发，并检查身份冲突；没有把认证 Cookie 当作公开编号。字段名语法依据 [RFC 6265 4.1.1](https://www.rfc-editor.org/rfc/rfc6265#section-4.1.1)。公共实现不是官方长期协议保证，真机与跨授权身份一致性仍须单独验收。

## 使用与上线开关

生产默认关闭 `DISTRIBUTION_QR_LOGIN_ENABLED`（夸克）、`DISTRIBUTION_UC_QR_LOGIN_ENABLED`（UC）和 `DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED`（阿里）。备份数据库后，显式运行原分销迁移命令至 schema v18，再注入凭证密钥环并按平台启用开关。v17增加UC，v18增加阿里，两次均在同一事务重建扫码授权表并保留已有平台记录及密文。应用启动会拒绝旧库，Web和worker必须采用同一个schema版本。该说明不代表已批准生产迁移；本轮仅使用临时库。

代理新增网盘账号时选择平台并填写备注，点击“扫码授权”进入独立窗口。夸克使用夸克APP，UC使用手机UC浏览器，阿里使用阿里云盘APP。服务端获取凭证、实际核对用户身份及容量后，页面显示账号昵称。核对账号、勾选授权并点击“确认绑定账号”后，本站创建新账号。UC手机扫码流程见 [UC官方指南](https://drive.uc.cn/b/article?id=da87f4210b7b46ffb9928e58c9444bf9)。

阿里使用官方网页原生刷新令牌，与现有 `AliyunPanClient` 的凭证类型一致。
官方passport轮询确认后才交换令牌，比较令牌响应与独立账号资料的明确
`user_id`，验证容量，保存本次交换后的最新刷新令牌。不使用第三方公共
OAuth中转，也不把开放平台令牌代入原生网页客户端。扫码Cookie编号不参与
网盘账号标识比对。固定端点、容量类型及身份冲突测试见
`tests/test_aliyun_qr_client.py`；真实账号兼容性仍以用户本次扫码结果为准。

绑定意味着本站可以使用该账号进行转存与分享，不能把它描述成只读授权。不要扫描来源不明的二维码；应核对主站域名及应用内授权信息。新增流程不覆盖已有账号凭证；编辑原账号仍走原凭证版本与归属保护。

二维码最多等待 120 秒；成功拿到凭证后最多允许 300 秒内确认。到期立即拒绝使用，后续新建/轮询请求清除到期密文；取消、失败、完成或会话撤销也清除临时凭证。这不是定时物理删除服务，完全没有后续请求时到期密文可留在加密库中，需纳入生产维护与保留策略。取消不会注销用户其他网盘会话或删除已绑定账号。网络异常不能被当成绑定失败：页面固定原创建请求/授权 ID，提供“重试请求”，丢响应后安全恢复；刷新浏览器只保存任务 ID、创建键和备注，不保存 Cookie。

浏览器禁止 sessionStorage、配额满或清理存储失败时，当前页面降级为内存状态并提示不要刷新，不能因此阻断成功回执或重复建号。此时不承诺跨刷新恢复，退出前应先取消未完成授权。轮询丢响应仍允许对已知任务发出取消请求，服务端租约栅栏拒绝迟到凭证；创建或绑定结果不确定时仍固定原请求重试，不静默换新任务。

## 调用链与保护

```text
代理会话 + CSRF → 创建短期授权 → 官方 token → 本地生成二维码
→ 当前会话轮询 → 官方确认 + ticket 换 Cookie + 只读身份/网盘验证
→ 服务端加密 ready 状态 → 用户明确确认
→ 同事务创建加密账号 / 完成授权回执 / 审计 → 刷新账号列表
```

所有接口仅 MAIN 控制域、当前代理登录会话可用：

| POST 路径 | 请求 |
| --- | --- |
| `/agent-api/v1/account-authorizations` | `{cloud_name,account_name}` 和 Idempotency-Key |
| `/<id>/poll`（相同基址） | `{}` |
| `/<id>/cancel` | `{}`，关闭开关后仍可取消 |
| `/<id>/commit` | `{confirmed:true}` |

账号归属来自认证，不接受 actor、tenant、Cookie、任意服务地址或目标账号。创建有代理/IP 和全局限流，每店最多 2 个活跃授权；轮询有两秒服务端节流及持久租约，跨进程不会并发交换同一 ticket。远端请求期间不持有数据库写锁。失效租约明确失败，不盲重试未知交换。

授权表引用当前 agent_sessions，退出、改密、暂停或撤销会话会级联清除授权，迟到结果不得写回。绑定与账号登记在同一事务；审计写入失败整体回滚；同一授权多次确认仅回放同一账号编号。物理账号全局重复绑定拒绝，不返回其他代理信息。

短期状态使用现有 AES-GCM 密钥环；AAD 的 `qr:<随机任务ID>` 字符串域与数字 cloud_account ID 不相交，并绑定 tenant。Cookie、ticket 和凭证密文均不出现在本站公开投影、URL、审计或日志；ticket 仅在受保护的官方 HTTPS 交换请求中发送。二维码自身必须包含匿名 challenge token，但不包含扫码后的 Cookie。第三方图片服务、公共授权中转和 Cookie 回显接口均未接入。

各平台的扫码授权只访问代码内固定的官方 HTTPS 主机与路径。请求禁止重定向和环境代理，并校验 HTTP 状态、响应大小、Cookie 域和格式、账号标识及网盘认证结果。遇到验证码或额外校验，由用户本人处理。

身份和网盘验证请求可能再次刷新 Cookie，因此最终凭证在全部验证结束后重新读取、校验，再交给加密服务；不保存验证之前的旧 Cookie。容量字段按实际键存在性读取，合法的 0 不会被备用容量覆盖；显式返回 null、布尔值、字符串或容器均拒绝，不伪装成 0。

## 密钥与恢复

换钥报告增加 `qr_sessions_using_old_keys`；存在仍有效的旧钥授权时 `ok=false`，需要等待到期或显式取消，再复核。不会悄悄换用另一代理的凭证。上线预检也解密认证未过期授权状态。旧备份仍需要保留对应旧钥，不能仅因当前授权结束就销毁备份恢复所需密钥。

恢复快照不会撤回官方已经生成的网盘会话。数据库恢复后不要自动确认旧授权；先核对当前登录会话、有效期、密钥和远端状态。生产还需运行磁盘/WAL、失败率、授权积压及登录滥用监控。

## 验收与预览边界

`tests/test_distribution_qr.py` 22 项服务/API 专项，`tests/test_quark_qr_client.py` 12 项协议/预览保护专项，另有 v8→v9 迁移回归。涵盖跨店/跨会话、加密挪用、原子绑定/回滚、重复物理账号、确认、限额、并发、取消/撤销后的迟到响应、到期、旧钥、Cookie 刷新/非法末次 Cookie、容量类型及脱敏。旧手动账号 37 项专项已通过。

`npm test` 包含 `tests/agent-qr.test.cjs` 的 10 项扫码前端状态机测试及原有 14 项资源导入测试；扫码测试不依赖新浏览器/DOM 包。临时存储异常与旧 Cookie/错误容量回归先在原实现上实际失败，再修复通过，不把未复现的推断冒充验证。

`scripts/qa_distribution_qr.js` 在显式模拟环境运行真实 HTTP 与临时数据库，验证两个阶段的丢响应恢复、确认、取消、未支持平台禁用、本地二维码及桌面/手机。补充禁止恢复存储后绑定和再次新增、轮询断网取消、预览检测被拒绝且账号状态不变；页面脚本异常为 0。故障注入的网络失败和预期 503 不计为未处理脚本异常。模拟页面明确标识不可真实扫码。发现并修复了手机弹窗继承旧 max-width 后越界的问题。

历史检查点验证匿名获取二维码、等待状态和本地取消。2026-11-04 用户本人真机确认后，已实际收到官方登录票据并补全 Cookie；旧分支因网页响应缺少 UID 而拒绝绑定，备用配置接口也未返回身份。本轮补充新签发 `__uid` 的严格识别后，身份/容量/本人最终绑定/刷新保留均实际通过；账号和绑定审计各一条，无积分流水。完整脱敏结果在 `output/quark-resume-20261104/`。单次绑定不证明全部真实平台或文件链路通过，没有代用户在手机确认或勾选保存凭证。

```text
python scripts/run_distribution_admin_demo.py --port 5029 --qr-login-demo
python scripts/run_distribution_admin_demo.py --port 5030 --qr-login-live
python scripts/run_distribution_admin_demo.py --port 5083 --uc-qr-login-live
python scripts/run_distribution_admin_demo.py --port 5086 --aliyun-qr-login-live
python scripts/run_quark_live_acceptance.py --provider uc --port 5085 --output <新的绝对路径>
```

第一条完全模拟。三个联网模式分别仅允许固定的夸克、UC或阿里官方授权端点，搜索、转存、删除、支付及独立账号检测均禁用，后台worker停止。四种预览均只监听回环并各用独立临时库及密钥，重新启动生成新库和新密钥。扫码预览会话按端口隔离。测试代理账号为 `review.agent / Agent-Isolated-Review-2026`。

用户真机验收应依次确认：二维码来自自己的主站页面、官方 APP 明确确认、页面昵称正确、勾选后仅创建一个账号、刷新后账号仍在且未回显凭证。取消不应创建账号；重复绑定应被拒绝。遇到验证码或安全校验由用户本人处理，不绕过。真实转存、账号独立检测、保活和七天回收另在批准的真实隔离环境验收，不能用此扫码专用预览证明通过。

单文件真机验收另用 `scripts/run_quark_live_acceptance.py`，默认5072，
`--output`必须是父目录已存在的新绝对路径。它使用独立临时库和内存
密钥、固定官方HTTPS/TLS/禁止重定向、选定源文件及新目标目录白名单；
绑定后自动运行一次。仅允许一次建目录/转存/分享，未知写响应停止且
不可重放。目标文件保留、分享一天过期，不删除远端文件；不扫描其他
私人目录、不下载、不开业务worker或计费。生产默认行为不变，该脚本
不是生产启动方式。服务重启会失去临时凭证，不能用重跑脚本代替未知
副作用的核对。来源固定作者README及文件元数据见上述报告；源漂移会
在创建目录前拒绝执行。

本轮遇到 E 盘空间为零，导致预览 SQLite 和回归数据库报 disk I/O / disk full。测试临时目录、SQLite 临时目录、浏览器资料和输出切至 C 盘后复测；不得把磁盘满导致的失败记作通过。浏览器截图和临时结果位于 `%LOCALAPPDATA%/Temp/pan-qr-acceptance/`。未重置用户正在使用的 5022 旧预览库，生产库未迁移、无 commit/push/部署。
