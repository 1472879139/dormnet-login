"""
CQUPT 校园网登录常量定义

适配 CQUPT Dr.COM ePortal 4.X 协议 (2026-12 升级版):
  - 门户首页/配置脚本: http://192.168.200.2/a41.js (动态读取 epHTTPPort / 加密配置)
  - 状态检测接口:       http://192.168.200.2/drcom/chkstatus
  - 方案配置接口:       http://192.168.200.2:{port}/eportal/portal/page/loadConfig
  - 登录/注销接口:      http://192.168.200.2:{port}/eportal/portal/login|logout
"""

# 校园网门户主机与默认端口 (端口会优先从 a41.js 的 epHTTPPort 动态获取)
PORTAL_HOST = "192.168.200.2"
PORTAL_WEB_PORT = 80
PORTAL_API_PORT = 803
PORTAL_JS_VERSION = "4.5.2"

# 探测地址 - 必要时访问外部 HTTP URL 以捕获强制门户 302 重定向中的 AC 参数
PROBE_URLS = [
    "http://www.msftconnecttest.com/redirect",
    "http://detectportal.firefox.com/success.txt",
    "http://www.baidu.com/",
    "http://httpbin.org/",
]

# 默认登录/注销服务器地址 (实际端口按 a41.js 动态确定)
LOGIN_URL = f"http://{PORTAL_HOST}:{PORTAL_API_PORT}/eportal/portal/login"
LOGOUT_URL = f"http://{PORTAL_HOST}:{PORTAL_API_PORT}/eportal/portal/logout"

# 设备类型配置
# terminal_type: 1=PC, 2=手机
# mac_type:      0=PC, 1=手机终端标记
# account_prefix: 0=PC(,0,), 1=手机(,1,)
DEVICE_CONFIG = {
    "pc": {
        "callback": "dr1003",
        "account_prefix": "0",
        "terminal_type": "1",
        "mac_type": "0",
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/141.0.0.0 Safari/537.36 Edg/141.0.0.0"
        ),
        "label": "PC (电脑端)",
    },
    "mobile": {
        "callback": "dr1005",
        "account_prefix": "1",
        "terminal_type": "2",
        "mac_type": "1",
        "user_agent": (
            "Mozilla/5.0 (Linux; Android 10; K) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/141.0.0.0 Mobile Safari/537.36 EdgA/141.0.0.0"
        ),
        "label": "Mobile (手机端)",
    },
}

# 运营商选项
# CQUPT 认证时需要选择运营商后缀
OPERATOR_MAP = {
    "telecom": "中国电信",
    "cmcc": "中国移动",
    "unicom": "中国联通",
    "xyw": "校园网",
}

# HTTP 请求超时 (秒)
REQUEST_TIMEOUT = 10

# 默认配置
DEFAULT_CONFIG = {
    "device": "mobile",
    "operator": "telecom",
    "auto_start": False,
    "keep_alive": True,
    "keep_alive_interval": 300,  # 断线重连间隔 (秒), 默认 5 分钟
    "remember_password": True,   # 默认记住密码，升级用户行为不变
    "auto_login": False,         # 启动时自动登录（需配合开机自启使用）
}
