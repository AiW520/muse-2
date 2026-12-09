"""Startup guards; no generated or hardcoded production credentials."""
def validate_startup_security(settings):
    if settings.database_url.startswith(('postgresql://', 'postgres://')) and settings.legacy_modules_enabled:
        raise RuntimeError('PostgreSQL 部署仅支持核心网关，旧注册/卡池模块必须禁用')
    weak = {'change-me', 'change-me-session-secret', 'admin', 'password', 'dev'}
    if settings.admin_password in weak or len(settings.admin_password) < 12:
        raise RuntimeError('请设置至少 12 字符的非默认 ADMIN_PASSWORD 后启动')
    if settings.session_secret in weak or len(settings.session_secret) < 24:
        raise RuntimeError('请设置至少 24 字符的随机 SESSION_SECRET 后启动')
    encryption_key = settings.signup_credentials_key or settings.session_secret
    if encryption_key in weak or len(encryption_key) < 24:
        raise RuntimeError('凭证加密密钥过弱，请设置 SIGNUP_CREDENTIALS_KEY')
