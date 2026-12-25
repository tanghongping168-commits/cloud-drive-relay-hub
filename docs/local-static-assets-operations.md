# 本地静态资源与二维码验收

## 范围

四个原页面布局（公共、管理员、登录、API 文档）沿用 Font Awesome Free
6.4.2，改为同源静态文件。原 CSS、全部 8 个引用字体和许可证完整保留，
不是换图标库、字体裁剪、品牌白标或依赖升级。来源、版本及哈希见
`docs/upstream-reuse-manifest.md` 和 `static/vendor/fontawesome/provenance.json`。
发布产物必须包含整个目录，不能只复制 CSS。不要删除许可证或字体内署名。

MAIN 的 Classic、Aurora、Cinema 查看弹窗复用已引入的 MIT
qrcode-generator，分享 URL 不再发送在线二维码服务。`local_qr.js` 同步
生成 GIF data URL，使用 UTF-8、M 级纠错和四模块留白；限制 2048 字节，
过长、库缺失或图像失败时明确提示，并保留复制、直接打开，不把链接发给
第三方降级。手机仍遵循原 PC 二维码开关，不强制显示桌面引导。
分销领取与代理扫码授权仍使用各自已有本地二维码入口，计费/归属不变。

此改动不承诺整站离线：搜索、网盘、支付、DNS 本来就需要网络；
配置的海报/友链/站点图片等仍可能外链。原可选 GitHub Star 计数是带超时的
非关键异步请求，仍然保留；原项目品牌、链接和法律声明没有被白标移除。

## 自动验证

```text
python scripts/run_checks.py
npm test
git diff --check
```

Python 专项检查精确哈希、字体相对路径和 HTTP 字节、内建模板无外部脚本/
CSS、三主题本地 QR 引用；JS 专项检查上游 UTF-8 位图一致、输入边界、
编码器异常恢复，没有联网降级。它们不是对真实用户扫码成功的证明。

`scripts/qa_local_static_assets.js` 只允许已确认临时库的
`http://127.0.0.1:5032`，拒绝对任意站点自动改设置。用 Playwright CLI
打开该临时实例，再执行 `run-code --filename`。脚本通过原管理员登录/API
切换主题/设置，`finally` 恢复原值；仅临时库，不允许对生产运行。
浏览器阻断外部请求，用合成搜索流与出链响应验证三主题桌面/真实手机 UA、
位图非空、库加载失败后的复制/打开、手机布局及本地字体实际加载。
扫码、网盘转存、收费及正式部署不在该浏览器证据范围内。

截图输出 `output/playwright/local-assets-{theme}-{desktop,fallback-mobile,mobile}.png`。
运行环境以 `distribution-implementation-progress.md` 的实际记录为准。

## 部署检查

- 对四个页面无缓存加载，字体与 CSS 应从本站返回 200，MIME 正确；
  核验静态资源缓存、代理路径和容器 COPY 没有漏掉字体/二维码库。
- 部署全新版本需同时更新模板和脚本，不能仅替换一份 JS。模板已调整版本号。
- CSP 应允许本站脚本、样式、字体和 `img-src data:`，同时复核现有内联脚本/
  样式的兼容策略。此处没有擅自开启会破坏原 UI 的全局 CSP。
- 在目标国内网络测试实际登录、搜索和链接交付；不把本地资产通过当成上游
  服务已可达，更不能替代 DNS/TLS、真实账号及支付验收。
