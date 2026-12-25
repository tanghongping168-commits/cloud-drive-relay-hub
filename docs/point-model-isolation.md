# 积分模型独立初始化验证

2026-10-22。对应 U17，补足“纯模型已搬入”之外的实际导入/构造证据。
这不是第二套钱包、数据库迁移或支付接入，也不是完整上线签收。

## 采用与调用边界

仍使用固定 NeoCore S05 的 `money.py`、`ledger_models.py`、`exceptions.py`，
原 MIT 许可证、来源及源码差异记录不变，不引入上游 engine/store/CLI。
积分桥接 `src/models/point_posting.py` 只校验本项目整数 PTS/分录；真正
过账仍由原 `src/db/wallets.py` 在调用方事务内完成，不增加余额副本。

审阅发现桥接为了引用 DistributionError，导入 `src.db.distribution`；
Python 会先执行旧 `src/db/__init__.py`，继而加载 connection/app_config
及 dotenv。此前整仓测试预先加载了这些包，不能证明独立使用时没有这种
配置耦合。新隔离测试在导入 `src.db` 前阻断并实际复现此问题，未读取
真实 .env 或访问客户库。

将同一个错误类移至纯标准库 `src/utils/distribution_errors.py`；
`src/db/distribution.py` 继续重导出该类，既有导入和 except 行为不变。
没有为了这个模型改写旧数据库包的初始化方式。其他旧模块原有配置读取
行为仍存在，不声称整个应用导入都变成无副作用。

PTS 注册表有一项**预期的进程内初始化**：注册固定 0 位小数的 PTS。
“独立无外部副作用”不等于完全不改变内存，也不提供任意用户币种配置。

## 独立进程门禁

`tests/test_point_model_isolation.py` 的四项专项验证：

1. 以新 Python 子进程 `-I -B -S`、临时空工作目录、最小环境运行，不加载
   site-packages，不复用主测试进程已经导入的应用模块。
2. 验证采用模型的构造、不可变性、不平衡拒绝；再验证积分桥接的最大
   整数、借贷映射、拒绝 bool/float/Decimal/字符串/越界及不平衡输入。
3. 导入闭包只接纳标准库和明确列出的本地纯模块；拒绝 src.db/configs/
   services、dotenv、Flask、安装式 neocore 等依赖，检查最终实际模块。
4. Python audit hook 阻断文件写入、配置/数据库读取、SQLite 连接、网络、
   子进程及文件系统修改；另以七项真实 API 尝试自检拦截器，确认临时目录
   仍为空。最后核对原数据库模块和新纯模块导出的异常是同一类。

标准库 dataclasses/copy 会尝试导入可选 Jython 兼容模块；测试准备时先
加载所需标准库，再安装严格闭包检查，避免把标准库可选探测误当业务依赖。
这不预加载/伪装本地业务模块，也没有 mock 目标模型的导入或校验。

这些拦截是已审源码的回归约束，不是对任意恶意原生扩展的安全沙箱。
原钱包事务/持久化/竞争由现有 W/V/K 回归证明，模型构造本身不是资金
已经过账的证据。代码导入无文件创建也不等于生产数据库已初始化。

## 验证结果与限制

本轮证据根 `%LOCALAPPDATA%/Temp/pan-model-isolation-review/`。
`checks-before/` 保留初次测试准备失败，`checks-before-confirmed/` 保留
实际 src.db 耦合失败；修复后模型/钱包专项 `checks-focused-python311/`
42 项通过。最终 Windows 3.11.15/3.14.3 各 1027 项整仓通过，详见实施
记录，含四项独立进程测试及原钱包、领取、迁移和异常回滚。

生产业务/schema/依赖/第三方源码没有因此修改；实际部署仍需 U16/R07
的目标 Linux 构建/初始化/运行验证，不能将本地 -S 测试当成镜像已签收。
