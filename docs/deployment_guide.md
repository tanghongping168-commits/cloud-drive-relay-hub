# pan-relay 生产环境部署与运维指南

本文档介绍 `pan-relay` 在生产服务器上的标准化容器部署、反向代理配置、数据备份与日常运维。

代理分销增量版请先阅读 [独立生产编排](distribution-production-orchestration.md)
和 [分销验收门槛](distribution-release-acceptance.md)。下方默认 Compose 仍是
原 MAIN Web/调度器方案，不包含全部分销进程；不能直接把它作为分销上线完成。
新配置尚未在目标 Linux 实跑，不要与旧服务混跑或未验收就开放收费/清理。

---

## 🚀 方式一：Docker Compose 生产部署（推荐）

### 1. 目录准备与克隆代码

```bash
git clone https://github.com/ucmao/pan-relay.git /opt/pan-relay
cd /opt/pan-relay
```

### 2. 环境变量配置 (`.env`)

复制环境变量模板：
```bash
cp .env.example .env
```

按需编辑 `.env` 文件：
```ini
# 服务端口
PORT=5004

# 系统时区
TZ=Asia/Shanghai

# 管理后台管理员登录凭据 (建议修改默认密码)
ADMIN_USERNAME=admin
ADMIN_PASSWORD=YourStrongPasswordHere

# JWT 安全密钥
SECRET_KEY=your_random_secret_key_here
```

### 3. 启动容器

```bash
# 构建镜像并后台启动容器
docker compose up -d --build

# 检查运行状态与健康检查
docker compose ps

# 查看实时运行日志
docker compose logs -f
```

---

## 🔒 生产环境反向代理配置 (Nginx / HTTPS)

建议在生产环境使用 Nginx 反向代理并配置 SSL 证书。

### Nginx 虚拟主机配置示例

```nginx
server {
    listen 80;
    server_name search.yourdomain.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name search.yourdomain.com;

    # SSL 证书路径
    ssl_certificate /etc/letsencrypt/live/search.yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/search.yourdomain.com/privkey.pem;

    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers HIGH:!aNULL:!MD5;

    # 客户端上传与请求体限制
    client_max_body_size 50M;

    location / {
        proxy_pass http://127.0.0.1:5004;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # 支持 SSE 流式搜索推流 (GET /api/v1/search/stream)
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 120s;
    }
}
```

> ⚠️ **重要提示**：因为系统支持流式搜索接口（SSE：`/api/v1/search/stream`），请务必在 Nginx 中配置 `proxy_buffering off;`，避免服务端推流被 Nginx 缓冲区拦截导致前端卡顿。

---

## 💾 数据持久化与备份策略

所有系统数据（账号池、转存资源、搜索源、系统配置、审计日志）均持久化保存在 SQLite 数据库：
* **数据目录**：`./data/pan_relay.db`
* **日志目录**：`./logs/`

### 自动热备份脚本示例 (crontab)

可配置 Linux 定时任务每天定时备份 SQLite 数据库文件：

```bash
#!/bin/bash
# /opt/scripts/backup_panrelay.sh
BACKUP_DIR="/opt/backups/pan-relay"
DATE=$(date +%Y%m%d_%H%M%S)
mkdir -p "$BACKUP_DIR"

# 使用 sqlite3 命令安全热备份（避免写入冲突）
sqlite3 /opt/pan-relay/data/pan_relay.db ".backup '$BACKUP_DIR/pan_relay_$DATE.db'"

# 清理 30 天前的旧备份
find "$BACKUP_DIR" -type f -name "pan_relay_*.db" -mtime +30 -delete
```

添加至系统定时任务：
```bash
# 每天凌晨 3 点自动备份
0 3 * * * /bin/bash /opt/scripts/backup_panrelay.sh
```

---

## ⏰ 内置后台定时任务说明

Docker Compose 的独立 scheduler 服务执行以下任务；直接运行生产 Web 服务 `python serve.py` 时，需另开 `python run_scheduler.py`。多个调度进程必须共享相同的数据目录，由文件锁保证仅一个主进程运行。临时分享任务与统一清理入口都遵循后台清理开关。开发启动 `python app.py` 会同时启动调度。

| 任务名称 | 执行周期 | 功能说明 |
| :--- | :--- | :--- |
| **`cleanup_expired_temp_shares`** | 每 30 分钟 | 扫描并物理删除已过期的动态转存临时分享链接 |
| **`cleanup_all_storage`** | 默认每 12 小时 | 根据后台设置的保留策略批量清理。调度进程每 10 秒读取周期更新，并回报实际采用的周期 |
| **`manual_storage_cleanup`** | 每 10 秒取一次任务 | 管理后台提交后先排队，由独立调度进程执行并显示结果 |
| **`scheduled_account_keepalive_job`** | 每 24 小时 | 对多账号池中所有有效账号执行静默保活与 Token 自动续期 |
| **`scheduled_resource_health_audit_job`** | 每 24 小时 | 对库内存量资源进行免登录批量健康巡检，标记死链与失效状态 |

## 代理分销增量部署

先备份并显式迁移至 schema v20，再配置账号加密、域名及实际启用的 worker。夸克、UC 与阿里云盘扫码可独立启用，默认关闭。新转存、远端恢复和代理文件自动回收按各自的已验收平台名单开放。固定 SQLite 3.54.1 的准备步骤见 [原生库说明](sqlite-native-operations.md)。上线前在目标 Linux 主机完成备份恢复、真实域名、容量及平台验收。扫码配置见 [网盘授权](distribution-qr-operations.md)。

手动清理两个入口共用一条队列。`POST /admin/api/storage-cleanup/run` 执行后台配置的范围，旧的 `POST /api/temp-shares/cleanup` 只处理临时分享。提交时带 16–128 位 `Idempotency-Key`，排队或运行时返回 202。相同请求编号查询已登记的结果，`GET /admin/api/storage-cleanup/run` 可查询最新结果。状态为部分完成或中断时，先核对记录再发新请求。例行任务不执行 `VACUUM`，数据库整理在维护窗口另行安排。

完整步骤、只读预检、离线恢复、异常回退和剩余上线门槛见 [分销上线验收手册](distribution-release-acceptance.md)。不要在原站直接运行演示或用旧数据库快照覆盖线上账本。
