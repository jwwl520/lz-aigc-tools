"""账号系统包 — 所有账号相关代码集中在此目录。

文件结构：
  auth_db.py        SQLite 数据库层（用户 / 访问日志 / 任务历史）
  auth_service.py   会话服务（HMAC 签名 Cookie、密钥管理）
  auth_routes.py    认证 API（登录 / 登出 / 改密）与登录页
  login.html        登录页面
"""
