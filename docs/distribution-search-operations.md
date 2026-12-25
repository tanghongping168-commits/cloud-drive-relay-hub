# 店铺公开配置与流式搜索

2026-10-21。保留 Flask/Jinja/原生 JS、三套主题、SQLite v9、现有搜索池与
领取票据。此模块不接支付，不搜索 MAIN 私有资源库，不改变领取价格。

## 接口

| 接口 | 返回与约束 |
| --- | --- |
| `GET /shop-api/v1/bootstrap` | 有效店铺域名的公开主题、联系方式、PC 二维码开关、必要主站入口、搜索能力和公开配置摘要版本；不返回余额、账号、凭证、租户 ID 或内部策略 |
| `POST /shop-api/v1/session` | 沿用现有 host-only/HttpOnly 访客身份和 CSRF；不是代理登录 |
| `GET /shop-api/v1/search?q=...` | 原同步 JSON 接口保留，返回安全票据列表 |
| `GET /shop-api/v1/search/stream?q=...` | 同源访客 SSE；逐批返回票据，不返回来源 URL、网盘账号或价格 |

bootstrap 不隐式创建访客。只允许已启用店铺域名，额外参数拒绝；配置版本
为公开响应字段的摘要，不是完整全局配置版本或数据库迁移版本。HTML 渲染
与该接口复用同一公开投影。长期不足才公开主站入口，未返回钱包明细。

搜索参数只允许单个 `q`，规范化后 2-80 字符。流式与同步共用 IP/访客/店铺
请求限制，以及已有全站日、每店日、全站五分钟持久预算。搜索不扣积分；
被准入的失败/空结果/主动断流仍占一次搜索预算，不能把它当作付费领取。
认证、坏参数及预算不足发生在 SSE 响应开始前，保留 400/403/429 JSON。

SSE 顺序为 `start`、零到多次 `update`、`complete`；每个 update 包含
`items`，每项只有 `result_id/title/cloud_name/expires_at`。complete 的 count
是本次已发出条数，不重新发送票据；最多 50 条，与同步模式相同。
等待上游时约每五秒输出注释心跳。部分结果后异常发送脱敏 error，不伪装
complete；已收到的合法票据仍受原店铺、访客和有效期校验。

## 客户端与取消

三套代理主题共用 delivery_client.js。原生 EventSource 负责 SSE/UTF-8
解析，不增加依赖或手写协议解析器。结果逐批出现，搜索期间可以直接领取
首批；网盘筛选保持当前选择。结果标题使用 textContent，不注入 HTML。

完成、错误、超时和新搜索均关闭旧连接；序列号丢弃迟到事件。不自动重连，
也不在断流后自动再发同步搜索，避免一次点击消耗两次搜索预算。没有原生
EventSource 或服务未声明流式能力时才使用原同步路径。客户端单次等待上限
60 秒；默认服务端上游预算 30 秒，部署调整须协调两者，不能用无限超时。

客户端主动断开后，WSGI 在观察到关闭并关闭迭代器时触发清理，逐层关闭
发现迭代器，停止后续调度并取消尚未开始的 future。Python 不能强制杀掉
已经执行的远端线程；这些调用仍受原来源超时和全局有界池限制，不宣称
断开网络就立刻中断所有上游请求。中断/异常的部分发现不写成完整缓存。

领取继续使用原 POST + 同一幂等键恢复；轮询、复制和打开不新建领取。
流式结果不会直接给浏览器原始链接，不能绕过逐次交付积分策略。

## Web 搜索准入

`DISTRIBUTION_SHOP_SEARCH_WORKERS` 默认每进程 2，整数 1-8，且必须不大于
`WEB_THREADS - 2`；WEB_THREADS 默认 8、范围 1-64。Flask 显式配置优先于
同名环境，运行时文件示例已包含该值。非法值、未留下两个非店铺搜索名额的
配置在只读预检与发布启动门禁均失败。自行嵌入 WSGI 时必须让配置与实际
服务器线程一致，不能只修改变量而仍启动不同线程数的服务。

同步和 SSE 共用同一个进程计数，所有店铺共享，不能通过切换接口或租户
绕过。超过上限立即返回 503/SEARCH_BUSY、Retry-After: 2，不排队等待，
不开始上游搜索、不消耗持久日搜索预算、不扣积分；原 IP/访客/店铺请求
频率限制仍会记此次请求。已经获得名额且被预算准入的请求按原规则计数。
前端不根据 Retry-After 自动重试，须由访客明确发起下一次搜索。

短互斥锁只保护计数，网络和 SQLite 业务期间不持有它。正常完成、异常、
开始前拒绝、断流、HEAD 或未迭代响应关闭都释放；释放幂等，旧响应重复关闭
不能减掉新请求的名额。复用 Werkzeug ClosingIterator 和 Response 关闭
回调，覆盖普通 generator.close 不执行未启动生成器 finally 的情况。
服务端必须遵守 WSGI 的 close 约定；遗漏 close 的自定义中间件仍不受支持。

这不是集群并发总量、跨进程租约或独立保留线程池。密码工作、原 MAIN 搜索、
数据库、慢客户端及入口请求仍可能竞争 Web 资源。收紧部署值不强杀已在执行
的请求；所有进程须一致部署，进程数变化后重新压测。真实负载、防刷和可用性
不能从此处默认值或一次本地复验推导。

## 部署与验收

响应为 `text/event-stream`、`no-store`、`X-Accel-Buffering: no`；这些头不能
自动证明代理/CDN 没有缓冲。目标反代和 CDN 必须实测首包、心跳、超时及
断连。Flask/Waitress 每个正在迭代的响应仍占 Web 执行资源，新增进程内
准入和原预算/有界上游池不等于完整连接容量或 DDoS 防护，必须与入口并发
限制共同做目标服务器压测。浏览器 HTTP/1 同源连接限制也需考虑。

权威 API 行为参考：[Flask 流式响应](https://flask.palletsprojects.com/en/stable/patterns/streaming/)、
[EventSource 文档](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events)。
关闭清理复用 [Werkzeug WSGI Helpers](https://werkzeug.palletsprojects.com/en/stable/wsgi/#werkzeug.wsgi.ClosingIterator)。
项目复用的是框架/浏览器能力和既有搜索逻辑，没有复制文档示例引擎。

隔离预览沿用 `scripts/run_shop_demo.py --port 5006 --search-delay 5`：只监听
loopback，临时 DB、合成账号/积分、禁止真实 HTTP 出网，分两批模拟结果。
delay 仅是测试夹具，不是生产搜索逻辑，也不代表真实上游性能。

接口/服务回归在 test_distribution_shop_api.py，前端状态机在
delivery-client.test.cjs；CI 的 npm test 已收集新用例，未宣称 GitHub CI 实跑。
原 qa_distribution_delivery.js 已兼容同步/流式路径，但脚本修改不等于本轮
已执行。最终测试记录与真实浏览器验收边界见实施记录；模拟成功不替代
真实搜索源、八平台、支付或 Linux 上线验收。

2026-10-21 容量复验：旧临时服务 6 个慢搜索均被接受，无关 QA 接口等待
4.703 秒；修复后两请求接受、四请求 503，QA 请求的 `<1 秒` 断言通过，
拒绝项未消耗日预算。两个跨店搜索仍在进行时 0.656 秒完成一次模拟领取，
同键重放不多扣。12 项容量/关闭专项、两项预检/启动门禁增量及两 Python
环境各 940 项回归通过，JS 66 项、全类别 npm 零告警；证据在
`%LOCALAPPDATA%/Temp/pan-shop-capacity-review/`。时序仅是本次本机证据。
浏览器仍关闭，未补完的主题 UI 验收没有据此变更为通过。
