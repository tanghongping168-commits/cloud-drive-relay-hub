# 代理域名接入与撤销

## 状态与边界

2026-10-19：应用生命周期代码和隔离验收已实现；生产主域名、DNS、服务器均由用户确认待定。没有配置真实解析、申请证书或部署入口，因此 **G03/G04/U13/U14 的真实环境验收未通过，不能据本文宣称已上线**。支付按用户要求最后处理。

- 域名模块引入于 schema v5，当前整套系统需显式迁移到 v13（v9 扫码、v10 元数据、v11 后台导出、v12 任务留证）；复用现有强制在线备份命令，不在导入应用时迁移。
- `dnspython==2.8.0` 负责 TXT/A/AAAA 协议解析；本项目只实现归属和状态编排。许可 ISC，包内自带许可；不拷贝其源码或改写 DNS 协议。
- Caddy 作为独立入口服务负责 ACME、证书存储与续期，不自行实现签证书。实际稳定版本、镜像摘要和 DNS 插件要在服务商确定后固定并验收，当前没有安装或替换入口服务。
- Nexior 仍仅为交互参考，本次原生页面不是其源码移植，不登记虚假的源码复用。

## 准备条件

1. 选择公开主域及托管店铺根域，泛解析到自己的公网入口。`DISTRIBUTION_MANAGED_DOMAIN` 只用于分配平台子域；代理不能占用根域或它的子域。
2. 设置 `DISTRIBUTION_INGRESS_IPS` 为入口真实公网单播 IP，最多 8 个，不能填写代理提供的任意地址、内网、回环、组播、带 zone 的 IPv6、映射/过渡地址或废弃的 `192.88.99.0/24` 中继网段。白名单校验不等于证明该 IP 属于运营方，实际归属仍须运维确认。
3. 入口配置托管根域通配证书及自动续期，DNS-01 插件/最小 DNS 权限按服务商设置。默认子域没有逐店申请公网证书或复制容器。
4. Web、DB、内部授权和 Caddy 置于受控主机网络，内部 Web/授权端口不得暴露公网。现有 `serve.py` 监听 0.0.0.0，必须配防火墙/容器网络限制；本模块不擅自修改原部署。
5. 生产必须 HTTPS、`DISTRIBUTION_COOKIE_SECURE=true`、独立强密钥和加密密钥环。不要使用演示地址或 IP。

## 进程

显式迁移命令仍为 `scripts/migrate_distribution.py --database ... --main-host ... --backup ...`，必须新备份路径。生产未执行。

设置 `DISTRIBUTION_ENABLED=true`、`DISTRIBUTION_DOMAIN_WORKER_ENABLED=true` 后独立运行：

```powershell
python run_domain_worker.py --database <database-path>
python run_domain_worker.py --database <database-path> --permission-port 5008
```

两条命令为两个进程，由服务管理器守护；第二个只监听回环。`--once` 用于巡检单次运行，不自启原应用或迁移。

按 Caddy 官方 On-Demand TLS HTTP permission 协议，入口的授权地址指向 `http://127.0.0.1:5008/internal/tls/permission`，自动附加 `domain` 参数。只读端点允许 200、拒绝 403；不进行 DNS 查询，不创建绑定，不要求证书已 active，以免首次签发死锁。只允许已登记、租户正常、归属证明有效且 verified/provisioning/active 的自有域名。

配置语法必须以最终固定的 Caddy 版本为准。已研究的 [S04 源码快照](https://github.com/caddyserver/caddy/blob/719db53e946181dd10a9aae36721c3251f7f8dc1/modules/caddytls/ondemand.go) 把旧 JSON `ask` 标为弃用，使用 `permission` 的 `http` 模块及 `endpoint` 字段；不能把历史 `ask` JSON 当作跨版本部署模板。本仓库没有安装该快照或提供未经真实验证的完整入口配置。

不要把授权端点反代到公网。若 Caddy 与授权进程不共享主机网络，必须另行设计受认证的私网通道，不能把监听改为 0.0.0.0 草率绕过。

2026-10-21 新增 [独立生产编排](distribution-production-orchestration.md)：
Web/permission 在单台 Linux 使用 host network，但分别只绑定回环端口，
入口保留真实 Host 并重建可信转发头；其余 worker 不映射端口。没有运行
真实 Docker/入口，不能据编排文件认为首次签发或续期已验收。

## 自有域名闭环

- 代理在总站 `/agent` 登记域名，系统生成店铺绑定的独立 TXT 值。原始值可从服务端强密钥和随机代际推导，仅摘要存库；不同代理/重绑/重置不能复用旧值。
- DNS 中设置 `_pan-relay.<域名>` TXT，A/AAAA 指向平台列出的真实 IP。当前不提供代理 DNS API 密钥上传，不代改其区域。
- 点击验证仅排队。巡检进程在数据库写事务之外查 DNS；全部地址必须在公网入口白名单，拒绝混入私网、第三方或未知 IPv6。
- TXT 与指向都通过后，先提交限时签发资格，再用固定 IP + 主机名 SNI/证书验证握手。所有解析地址的证书均有效才 active；首次 TLS 失败为 provisioning，允许入口稍后申请。
- 未完成的托管子域也会巡检 DNS/通配 TLS，成功后启用。`MANAGED_DOMAINS_READY=true` 是运维确认已有通配设施后的兼容开关，不能未验证就设 true。
- 每六小时重查，所有权证明 24 小时过期。明确 TXT 或地址不匹配立即停用；DNS 暂时超时不延长旧证明，防止故障被误判成永久授权。
- 证书由 Caddy 续期，本地巡检更新已观测到的最早证书到期时间；业务路由每次检查归属证明和证书到期，不依赖 Caddy 是否重新询问授权。
- 解绑立即取消业务路由和签发资格，即使缓存证书仍可握手也不能访问店铺。验证途中解绑/重置/暂停/租约过期的旧结果不能重新激活绑定。
- 每个新地址开始 TLS 前重新读取租约 token/期限、验证代际、证明期限、域名和租户状态；观察到撤销后不再发起下一个地址请求。网络调用期间不持有数据库读写锁。已在途请求不能撤回，检查与发出请求之间也不是跨网络的原子取消；最终结果仍须通过原写回栅栏。
- 默认子域不能删除；已解绑自有域可由原店重绑并得到新挑战。跨租户转移暂需平台核查后单独处理，不允许代理抢绑他人记录。

## 2026-10-21 边界增量审阅

| 问题 | 修复与验证 |
| --- | --- |
| DL-01 / P1：单独 `is_global` 可接受组播、旧 site-local 和某些中继地址，原域名链路没有与健康检测一致的限制 | 新增本地 `public_unicast_address`，复用标准库解析而非手写 IP 语法；域名配置、DNS 结果、最终 TLS socket 和健康探测共用。显式拒绝组播/保留/非公网、zone、mapped、6to4、Teredo 和 `192.88.99.0/24`。混合地址整次拒绝，预检/发布启动使用同一策略；正常 IPv4/IPv6 双栈仍通过。 |
| DL-02 / P1：多入口检查只在最后拒绝过期写回，撤销后仍会开始下一个 TLS 请求 | 每地址请求前只读复核授权；解绑、重置、租户暂停、证明撤销和租约到期均停止后续请求。DNS 期间重置阻止第一条 TLS；测试也验证回调可写库，不持有跨 I/O 锁。 |
| DL-03 / P2：DNS/TLS 错误写回被栅栏拒绝后，worker 仍报告未落库的错误状态 | 三条错误出口均检查写回布尔结果，失效统一返回 `STALE_CHECK`；只改变过期任务日志口径，不恢复绑定或延长其证明。 |

这些问题均有先失败后修复的合成证据；未连接特殊地址、未申请真实证书。
`tests/test_distribution_domains.py` 当前 42 项，`tests/test_network_utils.py` 5 项；
预检、发布和健康检测专项包含相同的错误地址边界。最新两环境整仓结果以
`distribution-implementation-progress.md` 为准，不把专项通过当作生产 DNS/TLS 验收。

标准库的分类不代表实际可达或运营方所有权，且数据库可能随 Python 补丁版变化。
依据：[Python ipaddress](https://docs.python.org/3/library/ipaddress.html)、
[IANA IPv4 特殊用途登记](https://www.iana.org/assignments/iana-ipv4-special-registry/)、
[IANA IPv6 特殊用途登记](https://www.iana.org/assignments/iana-ipv6-special-registry/)。
本地限制故意不支持 NAT64、映射或过渡入口；真实部署需常规公网双栈及出口防火墙，
不能通过放开这类地址解决 DNS 配置问题。没有升级运行时/依赖或改数据库结构。

## 故障与验收

跨进程最多两个域名检查；租约 300 秒。DNS 单查询预算 5 秒，TLS 单地址 8 秒；失败自动重查，状态/错误码不存异常正文。无可用巡检进程时授权随证明到期失效，监控必须检查进程与到期域名。

上线必须在测试 CA/隔离域名执行：自动子域访问；新自有域 TXT 不匹配/正确；首次签发；未验证拒签；过期/解绑后缓存证书访问被拒；TXT 删除；IPv4/IPv6 多入口；DNS 故障和恢复；证书续期与持久卷恢复；暂停/恢复；入口权限端点不可用。正式 CA、真实 DNS 和续期证据不能用单测代替。

隔离测试：`python -m unittest discover -s tests -p test_distribution_domains.py`。
页面验收：`scripts/run_distribution_demo.py --port 5007 --domain-ui-demo` 配合 `scripts/qa_distribution_domains.js`。**此模式使用临时库及演示 IP，绝不能复制到 DNS，且不运行 DNS/TLS worker。**

参考：[dnspython Resolver](https://dnspython.readthedocs.io/en/stable/resolver-class.html)、[Caddy On-Demand TLS](https://caddyserver.com/docs/automatic-https#on-demand-tls)。
