"""
CQUPT 校园网登录/注销 HTTP 客户端

适配 CQUPT Dr.COM ePortal 4.X 协议:
  1. 绕过系统代理/TUN，直接绑定校园网物理网卡连接 192.168.200.2
  2. 从 http://192.168.200.2/a41.js 动态读取 epHTTPPort、page_data_encrypt 等参数
  3. 从 http://192.168.200.2:{port}/eportal/portal/page/loadConfig 动态读取方案配置
     (program_index, page_index, login_method, no_filter_accandpwd, ac_logout 等)
  4. 从 /drcom/chkstatus、/a79.htm、重定向或本机网卡获取实时 IP/MAC/VLAN
  5. 按 ePortal 4.X 规范对凭据做 Base64 编码 + 按 IP XOR 十六进制加密参数
  6. 请求 /eportal/portal/login 或 /eportal/portal/logout 并解析 JSONP 响应
"""

import base64
import gzip
import http.client
import json
import random
import re
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Optional

from .config import (
    DEVICE_CONFIG,
    OPERATOR_MAP,
    PORTAL_API_PORT,
    PORTAL_HOST,
    PORTAL_JS_VERSION,
    PORTAL_WEB_PORT,
    PROBE_URLS,
    REQUEST_TIMEOUT,
)
from .logger import get_logger, sanitize_url

log = get_logger(__name__)

# Windows 上静默启动子进程，避免 --windowed exe 弹出黑色控制台闪烁
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ePortal 4.X ret_code 映射 (来自 a43.js portal_login_err)
_PORTAL_RET_CODE_MAP = {
    2: "终端 IP 已经在线",
    3: "系统繁忙，请稍后再试",
    5: "REQ_CHALLENGE 失败，请联系网络中心确认",
    6: "REQ_CHALLENGE 超时，请稍后再试",
    7: "Radius 认证失败",
    8: "Radius 认证超时，请稍后再试",
    9: "下线失败",
    10: "下线超时",
}


class LoginError(Exception):
    """登录/注销过程中的错误"""
    pass


class NetworkParamsError(LoginError):
    """获取网络参数失败 (可能未连接校园网)"""
    pass


class NetworkError(LoginError):
    """网络层错误（超时、连接失败等）—— 请求可能已被服务器处理但响应未到达"""
    pass


def normalize_mac(mac: str) -> str:
    """将 MAC 规范化为 12 位小写十六进制（去除冒号和短横线），无效时返回全零"""
    if not mac:
        return "000000000000"
    cleaned = re.sub(r"[-:\s]", "", mac).lower()
    if re.fullmatch(r"[0-9a-f]{12}", cleaned):
        return cleaned
    return "000000000000"


def compute_xor_key(seed: str) -> int:
    """ePortal 4.X 加密密钥派生 (对应 a41.js util.getkey)"""
    ret = 0
    for ch in seed:
        ret ^= ord(ch)
    return ret


def encrypt_param(value: Any, key: int) -> str:
    """ePortal 4.X 参数加密 (对应 a41.js util.enc_pwd)"""
    if value is None:
        return ""
    text = str(value)
    if text == "":
        return ""
    raw = text.encode("utf-8")
    return "".join(f"{b ^ key:02x}" for b in raw)


def _b64encode_utf8(value: str) -> str:
    """UTF-8 Base64 编码 (对应 a41.js util.base64Encode)"""
    if not value:
        return ""
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _extract_jsonp_json(body: str) -> dict:
    """从 JSONP 响应 callback({...}) 中提取 JSON 对象"""
    text = body.strip()
    if not text:
        raise ValueError("空响应")
    if "(" in text and ")" in text:
        start = text.index("(") + 1
        end = text.rindex(")")
        text = text[start:end].strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("响应不是 JSON 对象")
    return data


def _is_tun_or_ignored_ip(ip: str) -> bool:
    """过滤回环、链路本地以及 Clash/Mihomo TUN 虚拟段 (198.18.0.0/15)"""
    if not ip or ip == "0.0.0.0":
        return True
    if ip.startswith("127.") or ip.startswith("169.254."):
        return True
    if ip.startswith("198.18.") or ip.startswith("198.19."):
        return True
    return False


def _ip_priority(ip: str) -> tuple[int, str]:
    """校园网出口 IP 优先级: 10.x (CQUPT 内网) > 192.168.x > 172.16-31.x > 其他"""
    if ip.startswith("10."):
        return (0, ip)
    if ip.startswith("192.168."):
        return (1, ip)
    if ip.startswith("172."):
        parts = ip.split(".")
        if len(parts) == 4 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return (2, ip)
    return (3, ip)


def _list_local_ipv4s() -> list[str]:
    """快速枚举本机候选 IPv4 地址（毫秒级，排除回环与 TUN 虚拟网卡）"""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not _is_tun_or_ignored_ip(ip):
                ips.add(ip)
    except Exception:
        pass

    # 若 getaddrinfo 未返回任何可用 IP，则尝试 UDP 探测默认出口
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(1)
            s.connect((PORTAL_HOST, PORTAL_WEB_PORT))
            ip = s.getsockname()[0]
            s.close()
            if not _is_tun_or_ignored_ip(ip):
                ips.add(ip)
        except Exception:
            pass

    return sorted(ips, key=_ip_priority)


def _get_mac_for_ip(local_ip: str) -> str:
    """通过 PowerShell 获取指定 IP 对应网卡的 MAC 地址 (12 位小写十六进制)

    在 Hyper-V/VPN/Clash TUN 等虚拟网卡存在时，uuid.getnode() 可能返回错误的 MAC，
    因此优先通过 IP 反查正确网卡。
    """
    if not local_ip or local_ip == "0.0.0.0":
        return ""
    try:
        ps_cmd = (
            f"Get-NetIPAddress -AddressFamily IPv4 -IPAddress '{local_ip}' "
            f"| Get-NetAdapter | Select-Object -First 1 -ExpandProperty MacAddress"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NoLogo", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_CREATE_NO_WINDOW,
        )
        if result.returncode == 0 and result.stdout.strip():
            mac = normalize_mac(result.stdout.strip())
            if mac != "000000000000":
                return mac
    except Exception:
        pass
    return ""


def _parse_a41_settings(js_text: str) -> dict:
    """从 a41.js 提取门户运行配置 (端口与加密设置)"""
    settings = {
        "ep_http_port": PORTAL_API_PORT,
        "page_data_encrypt": True,
        "encryption_type": "0",
        "secret_key": "drcom",
        "apg_switch": False,
    }

    m = re.search(r"var\s+epHTTPPort\s*=\s*['\"]?(\d+)['\"]?", js_text)
    if m:
        settings["ep_http_port"] = int(m.group(1))

    m = re.search(r"var\s+page_data_encrypt\s*=\s*['\"]?(\d+)['\"]?", js_text)
    if m:
        settings["page_data_encrypt"] = m.group(1) == "1"

    m = re.search(r"var\s+encryption_type\s*=\s*['\"]?(\d+)['\"]?", js_text)
    if m:
        settings["encryption_type"] = m.group(1)

    m = re.search(r"var\s+secret_key\s*=\s*['\"]([^'\"]*)['\"]", js_text)
    if m:
        settings["secret_key"] = m.group(1)

    m = re.search(r"var\s+apg_switch\s*=\s*['\"]?(\d+)['\"]?", js_text)
    if m:
        settings["apg_switch"] = m.group(1) == "1"

    return settings


def _parse_a79_network_vars(html_text: str) -> dict:
    """从 /a79.htm 提取 Dr.COM 内核注入的终端 IP/MAC/VLAN 变量"""
    def _find_var(name: str) -> str:
        m = re.search(rf"\b{name}\s*=\s*['\"]([^'\"]*)['\"]", html_text)
        return m.group(1).strip() if m else ""

    ip = _find_var("v46ip") or _find_var("ss5") or _find_var("v4ip")
    mac = normalize_mac(_find_var("ss4") or _find_var("olmac"))
    vlan = _find_var("vlanid") or "0"
    ipv6 = _find_var("v6ip") or _find_var("myv6ip")
    return {
        "wlanuserip": ip,
        "wlanuseripv6": ipv6,
        "mac": mac,
        "vlan": vlan,
        "wlanacname": "",
        "wlanacip": "",
    }


class CquptClient:
    """CQUPT 校园网认证客户端 (ePortal 4.X)"""

    def __init__(self, timeout: int = REQUEST_TIMEOUT):
        self._timeout = timeout
        self._cached_params: Optional[dict] = None      # 缓存网络参数供跨会话参考
        self._source_ip: Optional[str] = None           # 可直连 192.168.200.2 的本机出口 IP
        self._last_online_info: Optional[dict] = None   # 最近一次检测到的在线会话信息
        self._portal_cfg_cache: Optional[tuple[float, dict]] = None  # (timestamp, cfg)

    # ------------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------------

    def get_cached_params(self) -> Optional[dict]:
        """获取登录时缓存的网络参数 (供跨会话持久化使用)"""
        return self._cached_params

    def set_cached_params(self, params: Optional[dict]) -> None:
        """恢复缓存的网络参数 (从配置文件恢复)"""
        self._cached_params = params

    def get_last_online_info(self) -> Optional[dict]:
        """获取最近一次状态检测得到的在线会话详情 (账号、IP、是否手机端等)"""
        return self._last_online_info

    @staticmethod
    def build_local_network_params(preferred_ip: Optional[str] = None) -> dict:
        """从本机系统信息构造网络参数（兜底方案）

        优先选择校园网物理网卡 IP (10.x / 非 TUN 虚拟网卡) 及对应 MAC。
        """
        local_ip = preferred_ip or ""
        if not local_ip or _is_tun_or_ignored_ip(local_ip):
            candidates = _list_local_ipv4s()
            local_ip = candidates[0] if candidates else "0.0.0.0"

        mac = _get_mac_for_ip(local_ip)
        if not mac:
            mac_int = uuid.getnode()
            mac = normalize_mac(
                ":".join(f"{(mac_int >> (8 * i)) & 0xFF:02X}" for i in range(5, -1, -1))
            )

        return {
            "wlanuserip": local_ip,
            "wlanuseripv6": "",
            "wlanacname": "",
            "wlanacip": "",
            "mac": mac,
            "vlan": "0",
        }

    def check_auth_status(self) -> str:
        """检测当前校园网认证状态 (直连门户，不受代理/TUN 干扰)

        优先查询 192.168.200.2/drcom/chkstatus，并在必要时结合 ePortal 4.X 的
        online_list (Radius 在线状态) 二次确认。

        返回:
            "authenticated"     - 已认证
            "not_authenticated" - 未认证 (在校园网内但未登录)
            "offline"           - 不在校园网环境 (无法连接 192.168.200.2)
        """
        probe_timeout = min(self._timeout, 3)

        # 1. 直连门户内核状态接口
        chk = self._fetch_chkstatus(timeout=probe_timeout)
        if chk is None:
            self._last_online_info = None
            log.info("认证状态检测: offline (无法连接门户 %s)", PORTAL_HOST)
            return "offline"

        chk_result = str(chk.get("result", "")).lower()
        live_ip = (
            str(chk.get("v46ip") or "").strip()
            or str(chk.get("ss5") or "").strip()
            or str(chk.get("v4ip") or "").strip()
            or self._source_ip
            or ""
        )
        live_mac = normalize_mac(
            str(chk.get("olmac") or "").strip() or str(chk.get("ss4") or "").strip()
        )
        if live_mac == "000000000000" and live_ip:
            live_mac = _get_mac_for_ip(live_ip) or "000000000000"

        # 2. 如果内核已返回在线，尝试通过 online_list 补充 phone_flag 等信息
        if chk_result in ("1", "ok"):
            online = self._fetch_online_list(
                wlan_user_ip=live_ip,
                wlan_user_mac=live_mac,
                timeout=probe_timeout,
            )
            if online:
                self._last_online_info = online
            else:
                self._last_online_info = {
                    "user_account": str(chk.get("uid") or "").strip(),
                    "online_ip": live_ip,
                    "online_mac": live_mac,
                    "phone_flag": "",
                }
            log.info(
                "认证状态检测: authenticated (ip=%s, account=%s, phone_flag=%s)",
                live_ip,
                self._last_online_info.get("user_account", ""),
                self._last_online_info.get("phone_flag", ""),
            )
            return "authenticated"

        # 3. 内核返回 0 时，按 loadConfig.check_online_method=1 通过 online_list 复核
        online = self._fetch_online_list(
            wlan_user_ip=live_ip,
            wlan_user_mac=live_mac,
            timeout=probe_timeout,
        )
        if online:
            self._last_online_info = online
            log.info(
                "认证状态检测: authenticated (via online_list, ip=%s, phone_flag=%s)",
                live_ip,
                online.get("phone_flag", ""),
            )
            return "authenticated"

        self._last_online_info = None
        log.info("认证状态检测: not_authenticated (ip=%s)", live_ip)
        return "not_authenticated"

    def get_network_params(self, include_redirect_probe: bool = True) -> dict:
        """获取实时网络参数 (wlanuserip, mac, vlan, wlanacip, wlanacname, wlanuseripv6)

        优先顺序:
          1. 门户 /drcom/chkstatus (直连 192.168.200.2，快速可靠，不受代理/TUN 影响)
          2. 门户 /a79.htm 兜底提取终端 IP/VLAN
          3. 可选快速直连探测捕获 AC 302 重定向参数 (补充 wlanacip / wlanacname / mac)
          4. 本机网卡 IP 反查真实 MAC 补全全零 MAC
        """
        params: dict[str, str] = {
            "wlanuserip": "",
            "wlanuseripv6": "",
            "wlanacname": "",
            "wlanacip": "",
            "mac": "000000000000",
            "vlan": "0",
        }

        portal_reachable = False

        # 来源 1: /drcom/chkstatus
        chk = self._fetch_chkstatus(timeout=min(self._timeout, 4))
        if chk is not None:
            portal_reachable = True
            ip = (
                str(chk.get("v46ip") or "").strip()
                or str(chk.get("ss5") or "").strip()
                or str(chk.get("v4ip") or "").strip()
            )
            if ip and ip not in ("0.0.0.0", "000.000.000.000"):
                params["wlanuserip"] = ip
            ipv6 = str(chk.get("v6ip") or chk.get("myv6ip") or "").strip()
            if ipv6 and not ipv6.startswith("0000:0000:"):
                params["wlanuseripv6"] = ipv6
            mac = normalize_mac(
                str(chk.get("olmac") or "").strip() or str(chk.get("ss4") or "").strip()
            )
            if mac != "000000000000":
                params["mac"] = mac
            vid = chk.get("vid")
            if vid is not None and str(vid).strip() != "":
                params["vlan"] = str(vid).strip()

        # 来源 2: /a79.htm (若 chkstatus 未返回有效 IP)
        if not params["wlanuserip"]:
            a79 = self._fetch_a79_params(timeout=min(self._timeout, 4))
            if a79:
                portal_reachable = True
                for k, v in a79.items():
                    if v and (k != "mac" or v != "000000000000"):
                        params[k] = v

        # 来源 3: 仅在门户接口未获取到 IP 时，才尝试捕获外部 302 重定向参数（避免未认证时 DNS 阻塞）
        if include_redirect_probe and not params["wlanuserip"]:
            redirect_params = self._probe_redirect_params(timeout=min(self._timeout, 2))
            if redirect_params:
                portal_reachable = True
                for k in ("wlanuserip", "wlanacname", "wlanacip", "vlan", "wlanuseripv6"):
                    if redirect_params.get(k):
                        params[k] = redirect_params[k]
                if redirect_params.get("mac") and redirect_params["mac"] != "000000000000":
                    params["mac"] = redirect_params["mac"]

        if not portal_reachable and not params["wlanuserip"]:
            raise NetworkParamsError(
                "无法连接 CQUPT 校园网认证门户 (192.168.200.2)。\n\n"
                "可能原因:\n"
                "  1. 未连接 CQUPT 校园网 (WiFi 或有线)\n"
                "  2. 网卡尚未获取到校园网 IP\n"
                "  3. 防火墙或代理拦截了内网访问"
            )

        # 来源 4: 用本机直连出口 IP 和真实网卡 MAC 补全缺失值
        if not params["wlanuserip"]:
            local = self.build_local_network_params(preferred_ip=self._source_ip)
            params["wlanuserip"] = local["wlanuserip"]

        if not params["wlanuserip"] or params["wlanuserip"] == "0.0.0.0":
            raise NetworkParamsError("无法获取本机校园网 IP 地址，请检查网络连接")

        if params["mac"] == "000000000000":
            real_mac = _get_mac_for_ip(params["wlanuserip"])
            if real_mac:
                params["mac"] = real_mac

        # 若缓存中的 IP 与当前实时 IP 一致，可复用先前记录的 AC 参数
        if self._cached_params and self._cached_params.get("wlanuserip") == params["wlanuserip"]:
            for k in ("wlanacip", "wlanacname"):
                if not params[k] and self._cached_params.get(k):
                    params[k] = str(self._cached_params[k])

        log.info(
            "网络参数获取成功: wlanuserip=%s, mac=%s, vlan=%s, wlanacip=%s",
            params["wlanuserip"], params["mac"], params["vlan"], params["wlanacip"],
        )
        return params

    def login(
        self,
        username: str,
        password: str,
        device: str = "mobile",
        operator: str = "telecom",
    ) -> str:
        """执行校园网认证登录 (ePortal 4.X)"""
        if device not in DEVICE_CONFIG:
            raise LoginError(f"不支持的设备类型: {device}")

        if operator not in OPERATOR_MAP:
            raise LoginError(f"不支持的运营商: {operator}")

        log.info(
            "登录请求: username=%s, device=%s, operator=%s",
            username, device, operator,
        )

        # 1. 始终优先获取实时网络参数，避免 DHCP 更换 IP 后复用过期缓存
        net_params = self.get_network_params(include_redirect_probe=True)
        self._cached_params = net_params

        # 2. 动态拉取门户配置 (a41.js + loadConfig，登录时强制刷新确保方案索引最新)
        portal_cfg = self._load_portal_config(net_params, force_refresh=True)

        if portal_cfg.get("captcha_enable") or portal_cfg.get("enable_slide_verify"):
            raise LoginError("校园网门户已开启图形/滑块验证码，请使用浏览器手动登录")

        # 3. 构造 ePortal 4.X 登录参数 (严格对齐 a44.js login_portal + a43.js portal_login)
        dev = DEVICE_CONFIG[device]
        raw_account = username if "@" in username else f"{username}@{operator}"
        if portal_cfg["account_prefix"]:
            prefix_account = f",{dev['account_prefix']},{raw_account}"
        else:
            prefix_account = raw_account

        use_b64 = bool(portal_cfg["no_filter_accandpwd"])
        account_val = _b64encode_utf8(prefix_account) if use_b64 else prefix_account
        password_val = _b64encode_utf8(password) if use_b64 else password

        data = {
            "callback": dev["callback"],
            "login_method": str(portal_cfg["login_method"]),
            "is_base64encode": "1" if use_b64 else "0",
            "user_account": account_val,
            "user_password": password_val,
            "wlan_user_ip": net_params["wlanuserip"],
            "wlan_user_ipv6": "",
            "wlan_user_mac": normalize_mac(net_params.get("mac", "")),
            "wlan_vlan_id": str(net_params.get("vlan", "0")),
            "wlan_ac_ip": net_params.get("wlanacip", ""),
            "wlan_ac_name": net_params.get("wlanacname", ""),
            "authex_enable": "",
            "jsVersion": portal_cfg["js_version"],
            "uuid": "",
            "terminal_type": dev["terminal_type"],
            "lang": "zh-cn",
            "user_agent": dev["user_agent"],
            "enable_r3": str(portal_cfg["enable_r3"]),
            "mac_type": dev["mac_type"],
            "rcn": portal_cfg["rcn"],
            "operate": "portal_login",
            "business_type": "1",
            "program_index": portal_cfg["program_index"],
            "page_index": portal_cfg["page_index"],
        }

        headers = {
            "User-Agent": dev["user_agent"],
            "Referer": f"http://{PORTAL_HOST}/",
            "Accept": "*/*",
            "DNT": "1",
        }

        return self._do_portal_api_request(
            endpoint="/eportal/portal/login",
            data=data,
            portal_cfg=portal_cfg,
            term_ip=net_params["wlanuserip"],
            headers=headers,
            operation="登录",
        )

    def logout(
        self,
        username: str = "",
        password: str = "",
        device: str = "mobile",
        operator: str = "telecom",
    ) -> str:
        """注销校园网认证 (ePortal 4.X)

        ePortal 4.X 的 logout_portal 使用固定占位账号 drcom/123 + ac_logout +
        实时 IP/MAC，不再依赖本地保存的账号密码。
        """
        if device not in DEVICE_CONFIG:
            device = "mobile"

        log.info(
            "注销请求: username=%s, device=%s, operator=%s",
            username, device, operator,
        )

        # 优先获取当前实时 IP/MAC，失败时再兜底缓存或本机参数
        try:
            net_params = self.get_network_params(include_redirect_probe=False)
        except NetworkParamsError:
            net_params = self._cached_params or self.build_local_network_params(
                preferred_ip=self._source_ip
            )
            log.info(
                "无法从门户获取参数，使用兜底参数注销: ip=%s, mac=%s",
                net_params.get("wlanuserip"), net_params.get("mac"),
            )

        portal_cfg = self._load_portal_config(net_params, force_refresh=True)
        dev = DEVICE_CONFIG[device]

        # 严格对齐 a44.js logout_portal
        data = {
            "callback": dev["callback"],
            "login_method": str(portal_cfg["login_method"]),
            "user_account": "drcom",
            "user_password": "123",
            "ac_logout": str(portal_cfg["ac_logout"]),
            "register_mode": str(portal_cfg["register_mode"]),
            "wlan_user_ip": net_params["wlanuserip"],
            "wlan_user_ipv6": net_params.get("wlanuseripv6", ""),
            "wlan_vlan_id": str(net_params.get("vlan", "0")),
            "wlan_user_mac": normalize_mac(net_params.get("mac", "")),
            "wlan_ac_ip": net_params.get("wlanacip", ""),
            "wlan_ac_name": net_params.get("wlanacname", ""),
            "jsVersion": portal_cfg["js_version"],
            "program_index": portal_cfg["program_index"],
            "page_index": portal_cfg["page_index"],
        }

        headers = {
            "User-Agent": dev["user_agent"],
            "Referer": f"http://{PORTAL_HOST}/",
            "Accept": "*/*",
            "DNT": "1",
        }

        try:
            msg = self._do_portal_api_request(
                endpoint="/eportal/portal/logout",
                data=data,
                portal_cfg=portal_cfg,
                term_ip=net_params["wlanuserip"],
                headers=headers,
                operation="注销",
            )
            self._last_online_info = None
            return msg
        except NetworkError:
            # 网络层错误（超时、连接重置等）：注销请求可能已被服务器处理
            log.warning("注销网络错误，通过状态检测确认实际结果")
            try:
                status = self.check_auth_status()
                if status != "authenticated":
                    log.info("注销成功（服务器无响应，状态检测确认已断开）")
                    return "注销成功（服务器无响应，已通过状态检测确认）"
            except Exception:
                log.debug("注销后状态检测失败，忽略", exc_info=True)
            raise

    # ------------------------------------------------------------------
    # 门户直连与配置拉取
    # ------------------------------------------------------------------

    def _candidate_source_ips(self) -> list[Optional[str]]:
        """生成尝试直连门户的本机源 IP 列表（末尾保留 None 走系统默认路由）"""
        local_ips = _list_local_ipv4s()
        candidates: list[Optional[str]] = []
        if self._source_ip and self._source_ip in local_ips:
            candidates.append(self._source_ip)
        for ip in local_ips:
            if ip not in candidates:
                candidates.append(ip)
        candidates.append(None)
        return candidates

    def _portal_http_get(
        self,
        port: int,
        path: str,
        headers: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> tuple[int, bytes]:
        """直连校园网门户 (完全绕过系统 HTTP 代理，并在 TUN 环境下显式绑定校园网网卡)"""
        req_timeout = timeout if timeout is not None else self._timeout
        req_headers = {"Connection": "close"}
        if headers:
            req_headers.update(headers)

        candidates = self._candidate_source_ips()
        last_exc: Optional[Exception] = None

        for src_ip in candidates:
            conn = None
            try:
                src_addr = (src_ip, 0) if src_ip else None
                # 探测非缓存网卡时使用较短超时，避免多网卡下等待过久
                step_timeout = (
                    req_timeout
                    if (src_ip == self._source_ip or len(candidates) == 1)
                    else min(req_timeout, 2.5)
                )
                conn = http.client.HTTPConnection(
                    PORTAL_HOST,
                    port,
                    timeout=step_timeout,
                    source_address=src_addr,
                )
                conn.request("GET", path, headers=req_headers)
                resp = conn.getresponse()
                body = resp.read()
                content_encoding = (resp.getheader("Content-Encoding") or "").lower()
                status = resp.status
                conn.close()
                conn = None

                if content_encoding == "gzip" or body[:2] == b"\x1f\x8b":
                    try:
                        body = gzip.decompress(body)
                    except Exception:
                        pass

                if src_ip:
                    self._source_ip = src_ip
                return status, body
            except Exception as e:
                last_exc = e
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                # 缓存的源 IP 失效时清除，继续尝试下一个网卡
                if src_ip and src_ip == self._source_ip:
                    self._source_ip = None
                continue

        raise NetworkError(f"无法连接认证服务器 ({PORTAL_HOST}:{port}) - {last_exc}")

    def _fetch_chkstatus(self, timeout: float = 3.0) -> Optional[dict]:
        """查询 /drcom/chkstatus，返回解析后的 dict；不可达时返回 None"""
        try:
            status, body = self._portal_http_get(
                PORTAL_WEB_PORT,
                f"/drcom/chkstatus?callback=dr1002&jsVersion={PORTAL_JS_VERSION}",
                timeout=timeout,
            )
            if status != 200:
                log.debug("chkstatus 返回 HTTP %d", status)
                return None
            text = body.decode("gb18030", errors="replace")
            return _extract_jsonp_json(text)
        except Exception as e:
            log.debug("chkstatus 请求失败: %s", e)
            return None

    def _fetch_a79_params(self, timeout: float = 4.0) -> Optional[dict]:
        """读取 /a79.htm 并提取终端 IP/MAC/VLAN"""
        try:
            status, body = self._portal_http_get(
                PORTAL_WEB_PORT, "/a79.htm", timeout=timeout
            )
            if status != 200:
                return None
            html = body.decode("gb18030", errors="replace")
            parsed = _parse_a79_network_vars(html)
            return parsed if parsed.get("wlanuserip") else None
        except Exception as e:
            log.debug("a79.htm 请求失败: %s", e)
            return None

    def _fetch_a41_settings(self, timeout: float = 4.0) -> dict:
        """读取 /a41.js 提取门户端口与加密开关"""
        defaults = {
            "ep_http_port": PORTAL_API_PORT,
            "page_data_encrypt": True,
            "encryption_type": "0",
            "secret_key": "drcom",
            "apg_switch": False,
        }
        try:
            status, body = self._portal_http_get(
                PORTAL_WEB_PORT, "/a41.js", timeout=timeout
            )
            if status != 200:
                return defaults
            js_text = body.decode("gb18030", errors="replace")
            settings = _parse_a41_settings(js_text)
            log.debug("a41.js 配置: %s", settings)
            return settings
        except Exception as e:
            log.debug("读取 a41.js 失败，使用默认配置: %s", e)
            return defaults

    def _load_portal_config(
        self,
        net_params: dict,
        timeout: Optional[float] = None,
        force_refresh: bool = False,
    ) -> dict:
        """动态加载 ePortal 4.X 配置 (a41.js + page/loadConfig)"""
        if not force_refresh and self._portal_cfg_cache is not None:
            cached_ts, cached_cfg = self._portal_cfg_cache
            if time.monotonic() - cached_ts < 300 and cached_cfg.get("program_index"):
                return dict(cached_cfg)

        req_timeout = timeout if timeout is not None else min(self._timeout, 5)
        cfg = self._fetch_a41_settings(timeout=req_timeout)
        cfg.update({
            "program_index": "",
            "page_index": "",
            "login_method": 1,
            "no_filter_accandpwd": 1,
            "account_prefix": 1,
            "ac_logout": 1,
            "register_mode": 1,
            "enable_r3": 0,
            "rcn": "",
            "check_online_method": 1,
            "captcha_enable": 0,
            "enable_slide_verify": 0,
            "js_version": PORTAL_JS_VERSION,
        })

        query = urllib.parse.urlencode({
            "callback": "dr1002",
            "program_index": "",
            "wlan_vlan_id": str(net_params.get("vlan", "0")),
            "wlan_user_ip": net_params.get("wlanuserip", ""),
            "wlan_user_ipv6": net_params.get("wlanuseripv6", ""),
            "wlan_user_ssid": "",
            "wlan_user_areaid": "0",
            "wlan_ac_ip": net_params.get("wlanacip", ""),
            "wlan_ap_mac": "000000000000",
            "gw_id": "000000000000",
            "jsVersion": "4.X",
        })
        path = f"/eportal/portal/page/loadConfig?{query}"

        try:
            status, body = self._portal_http_get(
                cfg["ep_http_port"], path, timeout=req_timeout
            )
            if status == 200:
                payload = _extract_jsonp_json(body.decode("utf-8", errors="replace"))
                data = payload.get("data") or {}
                if isinstance(data, dict) and data:
                    cfg["program_index"] = str(data.get("program_index") or "")
                    cfg["page_index"] = str(data.get("page_index") or "")
                    cfg["login_method"] = int(data.get("login_method") or 1)
                    cfg["no_filter_accandpwd"] = int(data.get("no_filter_accandpwd") or 0)
                    cfg["account_prefix"] = int(data.get("account_prefix") or 0)
                    cfg["ac_logout"] = int(data.get("ac_logout") or 0)
                    cfg["register_mode"] = int(data.get("register_mode") or 0)
                    cfg["enable_r3"] = int(data.get("enable_r3") or 0)
                    cfg["rcn"] = str(data.get("rcn") or "")
                    cfg["check_online_method"] = int(data.get("check_online_method") or 0)
                    cfg["captcha_enable"] = int(data.get("captcha_enable") or 0)
                    cfg["enable_slide_verify"] = int(data.get("enable_slide_verify") or 0)
                    self._portal_cfg_cache = (time.monotonic(), dict(cfg))
                    log.info(
                        "门户配置加载成功: port=%d, program=%s, page=%s, encrypt=%s, b64=%s",
                        cfg["ep_http_port"],
                        cfg["program_index"],
                        cfg["page_index"],
                        cfg["page_data_encrypt"],
                        cfg["no_filter_accandpwd"],
                    )
        except Exception as e:
            log.warning("loadConfig 请求失败，使用默认门户配置: %s", e)

        return cfg

    def _fetch_online_list(
        self,
        wlan_user_ip: str,
        wlan_user_mac: str = "000000000000",
        timeout: float = 3.0,
    ) -> Optional[dict]:
        """查询 ePortal 4.X online_list，在线时返回第一条在线会话记录，否则返回 None"""
        if not wlan_user_ip:
            return None
        try:
            portal_cfg = self._load_portal_config(
                {"wlanuserip": wlan_user_ip, "mac": wlan_user_mac, "vlan": "0"},
                timeout=timeout,
            )
            data = {
                "callback": "dr1002",
                "program_index": portal_cfg["program_index"],
                "page_index": portal_cfg["page_index"],
                "user_account": "",
                "user_password": "",
                "wlan_user_mac": normalize_mac(wlan_user_mac).upper(),
                "wlan_user_ip": _b64encode_utf8(wlan_user_ip),
                "wlan_user_ipv6": "",
                "jsVersion": portal_cfg["js_version"],
                "uuid": "",
                "login_method": str(portal_cfg["login_method"]),
                "wlan_ac_ip": "",
            }
            qs = self._build_portal_query(data, portal_cfg, wlan_user_ip)
            status, body = self._portal_http_get(
                portal_cfg["ep_http_port"],
                f"/eportal/portal/online_list?{qs}",
                timeout=timeout,
            )
            if status != 200:
                return None
            resp_data = _extract_jsonp_json(body.decode("utf-8", errors="replace"))
            if str(resp_data.get("result", "")).lower() in ("1", "ok"):
                sessions = resp_data.get("list") or []
                if isinstance(sessions, list) and sessions:
                    return sessions[0]
                return {"online_ip": wlan_user_ip, "online_mac": wlan_user_mac}
        except Exception as e:
            log.debug("online_list 查询失败: %s", e)
        return None

    def _probe_redirect_params(self, timeout: float = 2.0) -> Optional[dict]:
        """快速尝试直连外部 HTTP 探测强制门户 302 重定向（用于获取无线 AC 参数）"""
        for probe_url in PROBE_URLS[:2]:
            parsed_url = urllib.parse.urlparse(probe_url)
            host = parsed_url.hostname
            port = parsed_url.port or 80
            path = parsed_url.path or "/"
            if parsed_url.query:
                path = f"{path}?{parsed_url.query}"
            if not host:
                continue

            conn = None
            try:
                src_addr = (self._source_ip, 0) if self._source_ip else None
                conn = http.client.HTTPConnection(
                    host, port, timeout=timeout, source_address=src_addr
                )
                conn.request("GET", path, headers={"Connection": "close"})
                resp = conn.getresponse()
                location = resp.getheader("Location") or ""
                status = resp.status
                resp.read()
                conn.close()
                conn = None

                if status in (301, 302, 303, 307, 308) and location:
                    parsed = self._parse_location_relaxed(location)
                    if parsed and (parsed.get("wlanuserip") or parsed.get("wlanacip")):
                        log.info("探测 %s → %d, Location: %s", probe_url, status, location)
                        return parsed
            except Exception:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                continue
        return None

    @staticmethod
    def _parse_location_relaxed(location: str) -> dict:
        """从重定向 URL 中宽松提取网络参数 (兼容多厂商 AC 参数名，对齐 a41.js term.init)"""
        query = location.split("?", 1)[1] if "?" in location else ""
        if not query:
            return {}
        parsed = urllib.parse.parse_qs(query)

        def _first(*names: str) -> str:
            for name in names:
                vals = parsed.get(name)
                if vals and vals[0].strip():
                    return vals[0].strip()
            return ""

        ip = _first("wlanuserip", "ip", "userip", "user-ip", "client_ip", "UserIP", "uip")
        mac_raw = _first("mac", "usermac", "user-mac", "wlanusermac", "umac", "client_mac")
        return {
            "wlanuserip": ip,
            "wlanuseripv6": _first("UserV6IP"),
            "wlanacname": _first("wlanacname", "sysname", "nasname", "nas-name"),
            "wlanacip": _first("wlanacip", "acip", "switchip", "nasip", "nas-ip"),
            "mac": normalize_mac(mac_raw) if mac_raw else "",
            "vlan": _first("vlan", "vlanid"),
        }

    # ------------------------------------------------------------------
    # 请求构造与响应解析
    # ------------------------------------------------------------------

    @staticmethod
    def _build_portal_query(data: dict, portal_cfg: dict, term_ip: str) -> str:
        """按 a41.js util._jsonp 规则编码/加密查询参数"""
        encrypt_enabled = bool(portal_cfg.get("page_data_encrypt", True))

        if encrypt_enabled:
            if str(portal_cfg.get("encryption_type", "0")) == "1":
                seed = str(portal_cfg.get("secret_key") or "drcom")
            else:
                seed = term_ip
            key = compute_xor_key(seed)
            encoded_items: list[tuple[str, str]] = []
            # a41.js formatParams 会将 callback 放在第一位
            if "callback" in data:
                encoded_items.append(("callback", encrypt_param(data["callback"], key)))
            for k, v in data.items():
                if k == "callback":
                    continue
                encoded_items.append((k, encrypt_param(v, key)))
            encoded_items.append(("encrypt", "1"))
        else:
            encoded_items = []
            if "callback" in data:
                encoded_items.append(("callback", str(data["callback"])))
            for k, v in data.items():
                if k == "callback":
                    continue
                encoded_items.append((k, "" if v is None else str(v)))

        encoded_items.append(("v", str(random.randint(500, 10499))))
        encoded_items.append(("lang", "zh"))
        return urllib.parse.urlencode(encoded_items)

    def _do_portal_api_request(
        self,
        endpoint: str,
        data: dict,
        portal_cfg: dict,
        term_ip: str,
        headers: dict,
        operation: str,
    ) -> str:
        """发送 ePortal 4.X JSONP 请求并解析响应"""
        port = int(portal_cfg.get("ep_http_port") or PORTAL_API_PORT)
        qs = self._build_portal_query(data, portal_cfg, term_ip)
        path = f"{endpoint}?{qs}"
        full_url = f"http://{PORTAL_HOST}:{port}{path}"

        log.debug("%s请求: %s", operation, sanitize_url(full_url))

        status, raw_body = self._portal_http_get(port, path, headers=headers)
        body = raw_body.decode("utf-8", errors="replace")

        if status >= 400:
            log.error(
                "%s失败: HTTP %d (URL: %s, body=%s)",
                operation, status, sanitize_url(full_url), body[:200],
            )
            raise NetworkError(f"{operation}失败: 认证服务器返回 HTTP {status}")

        return self._parse_response(body, operation)

    def _parse_response(self, body: str, operation: str) -> str:
        """解析 JSONP 响应，返回服务器消息"""
        if not body or len(body.strip()) <= 2:
            log.error("%s失败: 服务器返回空响应", operation)
            raise LoginError(f"{operation}失败: 服务器返回空响应")

        log.debug("%s响应: %s", operation, body[:300])

        try:
            data = _extract_jsonp_json(body)
        except (json.JSONDecodeError, ValueError):
            log.error("%s失败: 无法解析响应 JSON, body=%s", operation, body[:200])
            raise LoginError(
                f"{operation}失败: 无法解析服务器响应\n响应内容: {body[:200]}"
            )

        result = data.get("result", "")
        message = str(data.get("msg") or "").strip()
        ret_code = data.get("ret_code")

        if str(result).lower() not in ("1", "ok"):
            friendly = self._friendly_error(message, ret_code=ret_code, data=data)
            log.error(
                "%s失败: result=%s, ret_code=%s, raw_msg=%s, friendly=%s",
                operation, result, ret_code, message, friendly,
            )
            raise LoginError(f"{operation}失败: {friendly or '未知错误'}")

        log.info("%s成功: %s", operation, message or "ok")
        return message or f"{operation}成功"

    def _friendly_error(
        self,
        raw_msg: str,
        ret_code: Any = None,
        data: Optional[dict] = None,
    ) -> str:
        """将服务器错误信息映射为用户友好的中文提示

        兼容 ePortal 4.X 明文中文/英文错误、ret_code 错误码、over_mac_list 超限列表，
        以及旧版 ePortal Base64 编码错误信息。
        """
        # 1. 终端数量超限列表 (ePortal 4.X)
        if data and isinstance(data.get("over_mac_list"), list) and data["over_mac_list"]:
            devices = []
            for item in data["over_mac_list"][:3]:
                if isinstance(item, dict):
                    ip = item.get("online_ip", "")
                    mac = item.get("online_mac", "")
                    devices.append(f"{ip} ({mac})".strip())
            extra = f"（当前在线: {', '.join(devices)}）" if devices else ""
            base_msg = raw_msg or "同时在线终端数量已达上限，请先注销其他设备"
            return f"{base_msg}{extra}"

        # 2. 尝试严格 Base64 解码（仅限纯 ASCII 且符合 Base64 格式，避免破坏明文中文）
        decoded = raw_msg or ""
        if decoded and decoded.isascii() and len(decoded) >= 4 and len(decoded) % 4 == 0:
            if re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", decoded):
                try:
                    raw_bytes = base64.b64decode(decoded, validate=True)
                    candidate = raw_bytes.decode("utf-8")
                    if candidate and all(ch.isprintable() or ch.isspace() for ch in candidate):
                        decoded = candidate.strip()
                except Exception:
                    pass

        decoded_lower = decoded.lower()

        # 3. 关键词匹配
        if "userid" in decoded_lower:
            return "账号不存在，请检查学号是否正确"
        if "ldap" in decoded_lower or "auth" in decoded_lower:
            return "密码错误，请检查密码是否正确"
        if "operator" in decoded_lower or "isp" in decoded_lower or "unbind" in decoded_lower:
            return "运营商选择错误，请检查运营商设置"
        if "account" in decoded_lower and decoded.isascii():
            return f"账号异常: {decoded}"
        if "product" in decoded_lower and decoded.isascii():
            return f"套餐状态异常: {decoded}"

        # 4. 如果已有可读消息，直接返回
        if decoded:
            return decoded

        # 5. 按 ret_code 兜底
        try:
            code_int = int(ret_code)
            if code_int in _PORTAL_RET_CODE_MAP:
                return _PORTAL_RET_CODE_MAP[code_int]
        except (TypeError, ValueError):
            pass

        return ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止自动重定向的 HTTP handler (保留向后兼容)"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
