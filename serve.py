"""Local HTTP entrypoint. Production uses run_distribution_release.py."""
import os


if __name__ == "__main__":
    from src.configs.app_config import ADMIN_PASSWORD, SECRET_KEY

    if (not os.getenv("SECRET_KEY") or len(SECRET_KEY) < 32 or len(set(SECRET_KEY)) < 10
            or len(ADMIN_PASSWORD) < 12 or ADMIN_PASSWORD.casefold() == 'admin123'):
        raise SystemExit("本地 Waitress 需要配置至少 32 字符的 SECRET_KEY 和至少 12 字符的 ADMIN_PASSWORD")
    from app import app
    from src.services.admin_auth_service import is_using_default_password
    from waitress import serve
    if is_using_default_password():
        raise SystemExit("请先通过 scripts/reset_password.py 更新旧数据库的默认管理员密码")
    app.config.update(TRUSTED_HOSTS=["localhost", "127.0.0.1", "[::1]"], ADMIN_CSRF_REQUIRED=True)
    host = "0.0.0.0" if os.getenv("PAN_RELAY_LOCAL_CONTAINER") == "1" else "127.0.0.1"
    serve(app, host=host, port=int(os.getenv("PORT", "5004")), threads=int(os.getenv("WEB_THREADS", "8")))
