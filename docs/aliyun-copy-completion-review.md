# 阿里云盘复制完成判定复审

2026-10-26（北京时间）。本轮只修复原阿里客户端的完成判定与传输边界，
不改变schema v14、积分计费、广告配置、账号体系、依赖锁或三主题。
这属于其他平台恢复适配前必须补齐的正常转存前置条件，**不等于阿里或
其他六平台的崩溃后自动回查已经实现**。

## 问题与调用链

旧store把每个批量复制响应中的file_id视为完成依据，忽略async_task_id。
文件ID已经分配、任务仍Running/PartialSucceed/Failed时，也会继续清理广告、
植入广告和创建分享。如果该分享健康检测此时返回ok，可能登记不完整资源并
结算。另有3xx也被raise_for_status放行、非对象JSON返回上层的传输缺口。

原链路保留：访客领取→持久任务/冻结→原worker→原AliyunPanClient.store→
分享健康检查→原资源/临时分享→原单次capture。现在复制后先进行有界只读
任务查询，整批明确完成才进入原后续流程。失败/超时则返回原失败形状，
worker沿用reconciliation、期限释放和人工工作台；不重发copy/share/delete。

## 修补契约

- 原同步响应（缺少/空async_task_id，单项HTTP200/201）仍直接继续，无新增轮询。
  202必须有合法可查询任务；其他未知2xx单项不能冒充同步完成。正常HTTP层仍
  只接受2xx对象JSON，copy子项是更严格的业务完成约定。
- 校验目标file_id/任务ID、唯一性和显式批量响应ID；畸形/不完整/重复批量不能
  创建分享。保留原缺少批量id/status的旧同步兼容，不声称由此证明远端身份。
- 仍先通过原不可变intent/file机制保存每个有效的已分配ID，部分结果不丢失；
  ID分配不等于内容完成，也不因此授予自动删除权。
- 复用已有`/adrive/v4/batch`，只提交`/async_task/get`查询，每批≤100项，
  最多20轮，monotonic预算60秒；已完成任务不再轮询。最后一次响应也检查预算。
  原请求timeout20秒保留，正在阻塞的读取不能即时撤回，因此不是严格60秒
  wall-clock强杀承诺。后台原任务租约/保活和并发控制不变。
- 返回批量必须完整、唯一并对应请求任务ID；task body回显存在时也须对应。
  仅Succeed终态继续，Running等待，PartialSucceed/Failed/未知/畸形停止。
  有state/status两字段时须一致，兼容旧status-only。
- 明确错误、失败/跳过计数或终态total/consumed不相等都拒绝；可选计数存在时
  必须非负整数，bool/float等不能伪装计数。不依据HTTP200单独判断完成。
- 认证/匿名传输均不跟随重定向、强制TLS校验、仅返回2xx对象JSON；响应始终
  close，原payload/额外头/20秒超时不变，未增加写重试。

## 源码复用与许可

复用tickstep/aliyunpan-api固定提交
`84981629f078042e3d43b78964694eb6b55ce406`的只读任务批量请求结构，来自
`aliyunpan_web/file_save.go:getAsyncTaskGetBatchRequestList`，文件SHA256
`f6807274dfc8f1ba6ef4d52b608a950af0ee0885f5848ad33f020c1e88801c23`。
只移植id/method/url/body/headers形式到当前Python客户端，不引入Go SDK、
认证签名、写操作、上游无界循环或上游“状态200即成功”的判定。
本地上限/终态/错误/身份检查是升级部分，原v4批量端点保留。

Apache-2.0全文保存在src/vendor/aliyunpan_protocol/LICENSE，与上游全文仅
换行归一，原作者/来源/修改说明在THIRD-PARTY-NOTICES.md；原项目MIT和
其他许可证不变。检查的完整树无NOTICE。GPL-3.0 aligo仅研究，没有搬入源码。
其他下载文件仅作协议交叉核对，来源摘要见
output/aliyun-recovery-20261026/upstream/source-receipt-final.json。

来源：[固定上游复制/查询实现](https://github.com/tickstep/aliyunpan-api/blob/84981629f078042e3d43b78964694eb6b55ce406/aliyunpan_web/file_save.go)、
[官方PDS任务字段](https://help.aliyun.com/en/pds/drive-and-photo-service-dev/developer-reference/api-pds-2022-03-01-getasynctask)。
PDS与个人阿里云盘不是同一部署，文档只交叉核对字段，不能替代真实账号样本。
另发现PDS v2分享列表已废弃，而SDK个人盘用v3列表，不能为赶进度直接把v2
接口接到恢复服务。分享归属/盘ID/完整文件/分页及丢响应恢复须另行实现与实测。

## 实测边界

tests/test_aliyun_copy_completion.py新增26项。实际执行原客户端store、
轮询和requests.Response解析；五项链路用真实worker、临时SQLite/资源/
冻结/结算/恢复，只有网盘传输为合成，广告植入禁用、远端删除禁止。

正常同步/异步均保留两文件，10→9、冻结0、仅一次capture；部分成功、
20轮pending和HTTP302成功形状均无最终URL/资源/capture，9可用/1冻结，
下一轮不copy；原期限恢复至10/0。有效两个ID和intent保留，SQLite完整性/
外键检查通过。101项任务按100+1查询，缺失/重复/错任务/超时等也有反例。

早期11项旧实现33失败/1错误含subTest；传输复审20项中6失败/1错误；
202/其他2xx受理边界26项中5个失败子场景，原日志保留。不能把这些合成
平台响应说成真实平台测试。旧广告测试构造期依赖未配置MagicMock认证，
HTTP类型严格后报错；现仅隔离构造期认证，仍实际执行广告方法及请求响应。
旧token缓存夹具补明示status_code=200；未放宽正式客户端或删除旧断言。
相关新增/广告/缓存/八平台留证及runner共60项专项通过；早期整仓夹具错误
仍保留，完整最终数量与独立新镜像证据见本轮报告。

最终R3：Windows3.11.15、3.14.3和Linux3.11.17各1267项，0失败/错误/跳过，
301文件解析，实际SQLite3.54.1/source_id；JS102项与真实独立CSS构建通过。
正式候选712应用/资产/入口/许可逐项匹配，九角色健康/强杀/恢复/停止/清理通过，
有效官方库的当前归档断网扫描45包记录全等级0，npm全依赖0、零豁免。
见 [本轮报告](../output/aliyun-recovery-20261026/README.md)。这些是隔离证据，
不是当前真实网盘协议、所有外部副作用或目标上线签收。

## 尚未签收

2026-10-26 已进一步核对旧五阶段约束、worker 留证桥、恢复快照/准入和固定
个人盘上游端点，逐项持久合同与故障测试清单见
[重启恢复实施约束](aliyun-restart-recovery-design.md)。该文是下一代码增量的
实施输入，不是阿里恢复已经实现；schema/生产开关和白名单仍未变更。

后续阿里自动恢复必须证明以下链路，不能把本轮内存轮询直接当成恢复模块：

1. 远端写前固定原物理账号与目标drive；受理后逐项持久保存真实task/file映射，
   无task的同步响应与未知/丢响应要分开，不生成本地伪task冒充服务端证据。
2. 进程重启后只查询既有任务/文件/分享，复核原账号、盘、所有顶级文件与分享
   的精确集合、期限和状态；同名文件、时间接近或部分匹配不足以自动结算。
3. 复用原查询租约/预算/代际栅栏和原资源/逐领取结算事务；暂停、换代、转MAIN、
   过期或人工核对后的迟到响应不能覆盖已交付内容或追扣。
4. 明确没有可靠分享回执的窗口，不能因列表没找到就重建分享；分页循环/超限、
   多候选、未知物理状态保留待核对。新增持久结构须独立显式备份迁移验收。
5. 对写发出前后、留证提交前后、查询后/结算前后执行真实进程强杀与WAL恢复，
   最后用专用真实账号验证当前平台协议、归属和全部副作用。

本轮未启用或扩展remote_transfer_recovery_service的两平台白名单，没有
给阿里伪造异步checkpoint任务、没有改库或增加恢复角色。六平台的持久任务
留证/崩溃后只读恢复、真实账号与手机扫码、收益/文件归属和删除、目标环境、
剩余MAIN/代理页面配置组合及支付仍依原矩阵保留。支付最后处理。
**整体release_approved=false**；无生产迁移、真实网盘写入/删除、部署、
commit/push或计划任务。
