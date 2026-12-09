import os
import subprocess
import sys
import unittest
from unittest import mock


PACKAGE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PARENT_DIR = os.path.dirname(PACKAGE_DIR)
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)


class SimpleVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeWidget:
    def __init__(self):
        self.config = {}

    def configure(self, **kwargs):
        self.config.update(kwargs)


class RecordingConfigManager:
    def __init__(self, initial=None):
        self.data = dict(initial or {})
        self.saved = None

    def load(self):
        return dict(self.data)

    def save(self, config):
        self.saved = dict(config)
        self.data = dict(config)


class FakeAutoStart:
    def __init__(self, success=True):
        self.success = success
        self.calls = []

    def set_enabled(self, enabled):
        self.calls.append(enabled)
        return self.success


class GuiRegressionTests(unittest.TestCase):
    def make_gui_shell(self, *, password="secret", interval="300"):
        from dormnet_login.gui import CquptLoginGUI

        gui = object.__new__(CquptLoginGUI)
        gui._username_var = SimpleVar("20240001")
        gui._password_var = SimpleVar(password)
        gui._device_var = SimpleVar("Mobile (手机端)")
        gui._operator_var = SimpleVar("中国电信")
        gui._auto_start_var = SimpleVar(False)
        gui._keep_alive_var = SimpleVar(False)
        gui._interval_var = SimpleVar(interval)
        gui._remember_password_var = SimpleVar(True)
        gui._auto_login_var = SimpleVar(False)
        gui._config = {}
        return gui

    def test_save_settings_never_persists_plaintext_password(self):
        gui = self.make_gui_shell(password="plain-secret")
        config_mgr = RecordingConfigManager({"encrypted_password": "ciphertext"})
        gui._config_mgr = config_mgr
        gui._show_popup = lambda *args: None
        gui._start_keep_alive = lambda: None
        gui._stop_keep_alive = lambda: None

        gui._on_save_settings()

        self.assertIsNotNone(config_mgr.saved)
        self.assertNotIn("password", config_mgr.saved)
        self.assertEqual(config_mgr.saved["encrypted_password"], "ciphertext")

    def test_keep_alive_interval_uses_safe_default_for_invalid_values(self):
        gui = self.make_gui_shell(interval="0")

        config = gui._collect_config()

        self.assertEqual(config["keep_alive_interval"], 300)

    def test_keep_alive_interval_has_minimum_for_small_positive_values(self):
        gui = self.make_gui_shell(interval="10")

        config = gui._collect_config()

        self.assertEqual(config["keep_alive_interval"], 30)

    def test_auto_start_toggle_persists_config_when_system_change_succeeds(self):
        gui = self.make_gui_shell()
        gui._auto_start_var = SimpleVar(True)
        gui._config_mgr = RecordingConfigManager({"auto_start": False})
        gui._autostart = FakeAutoStart(success=True)
        gui._set_message = lambda *args: None

        gui._on_auto_start_toggle()

        self.assertEqual(gui._autostart.calls, [True])
        self.assertTrue(gui._config_mgr.saved["auto_start"])

    def test_logout_allows_empty_credentials(self):
        gui = self.make_gui_shell(password="")
        gui._is_logging = False
        gui._actually_disconnected = False
        gui._draw_status_dot = mock.Mock()
        gui._set_message = mock.Mock()
        gui._set_logging_state = mock.Mock()
        started = []

        class FakeThread:
            def __init__(self, target, args, daemon):
                self.target = target
                self.args = args
                self.daemon = daemon

            def start(self):
                started.append(self.args)

        with mock.patch("dormnet_login.gui.threading.Thread", FakeThread):
            gui._on_logout()

        gui._set_logging_state.assert_called_once_with(True)
        self.assertEqual(started[0][0], "20240001")
        self.assertEqual(started[0][1], "")

    def test_logged_in_controls_stay_locked_without_credentials(self):
        gui = self.make_gui_shell(password="")
        gui._login_button = FakeWidget()
        gui._logout_button = FakeWidget()
        gui._username_entry = FakeWidget()
        gui._password_entry = FakeWidget()
        gui._device_combo = FakeWidget()
        gui._operator_combo = FakeWidget()
        gui._remember_password_cb = FakeWidget()

        gui._set_logged_in_controls()

        self.assertEqual(gui._username_entry.config["state"], "disabled")
        self.assertEqual(gui._password_entry.config["state"], "disabled")
        self.assertEqual(gui._device_combo.config["state"], "disabled")


class EntryPointRegressionTests(unittest.TestCase):
    def test_run_py_can_be_imported_from_package_directory(self):
        result = subprocess.run(
            [sys.executable, "-c", "import run"],
            cwd=PACKAGE_DIR,
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_source_autostart_launches_run_py_not_main_py_directly(self):
        from dormnet_login.autostart import AutoStartManager

        with mock.patch.object(AutoStartManager, "_is_frozen", return_value=False):
            command = AutoStartManager._build_launch_command()

        self.assertIn("run.py", command)
        self.assertNotIn("main.py", command)


class EPortalV4ClientTests(unittest.TestCase):
    @staticmethod
    def _decrypt_param(hex_str: str, key: int) -> str:
        if not hex_str:
            return ""
        raw = bytes(b ^ key for b in bytes.fromhex(hex_str))
        return raw.decode("utf-8")

    def test_xor_key_and_encrypt_match_a41_js(self):
        from dormnet_login.client import compute_xor_key, encrypt_param

        key = compute_xor_key("10.16.1.100")
        self.assertEqual(key, 40)
        enc = encrypt_param("dr1005", key)
        self.assertEqual(self._decrypt_param(enc, key), "dr1005")
        self.assertEqual(encrypt_param("", key), "")

    def test_normalize_mac_strips_separators_and_handles_invalid(self):
        from dormnet_login.client import normalize_mac

        self.assertEqual(normalize_mac("AA:BB:CC:DD:EE:FF"), "aabbccddeeff")
        self.assertEqual(normalize_mac("AA-BB-CC-DD-EE-FF"), "aabbccddeeff")
        self.assertEqual(normalize_mac(""), "000000000000")
        self.assertEqual(normalize_mac("invalid"), "000000000000")

    def test_parse_a41_settings(self):
        from dormnet_login.client import _parse_a41_settings

        sample = """
        var epHTTPPort=803;
        var page_data_encrypt='1';
        var encryption_type='0';
        var secret_key='drcom';
        var apg_switch='0';
        """
        parsed = _parse_a41_settings(sample)
        self.assertEqual(parsed["ep_http_port"], 803)
        self.assertTrue(parsed["page_data_encrypt"])
        self.assertEqual(parsed["encryption_type"], "0")
        self.assertEqual(parsed["secret_key"], "drcom")
        self.assertFalse(parsed["apg_switch"])

    def test_tun_ip_filtered_and_campus_ip_prioritized(self):
        from dormnet_login.client import _ip_priority, _is_tun_or_ignored_ip

        self.assertTrue(_is_tun_or_ignored_ip("198.18.0.1"))
        self.assertTrue(_is_tun_or_ignored_ip("127.0.0.1"))
        self.assertTrue(_is_tun_or_ignored_ip("169.254.1.2"))
        self.assertFalse(_is_tun_or_ignored_ip("10.16.1.100"))
        ordered = sorted(["172.19.96.1", "10.16.1.100", "192.168.1.5"], key=_ip_priority)
        self.assertEqual(ordered[0], "10.16.1.100")

    def test_mobile_login_encodes_base64_and_xor_on_port_803(self):
        import base64
        import urllib.parse
        from dormnet_login.client import CquptClient, compute_xor_key

        client = CquptClient()
        captured = {}

        def fake_get(port, path, headers=None, timeout=None):
            if path == "/a41.js":
                return 200, b"var epHTTPPort=803; var page_data_encrypt='1'; var encryption_type='0';"
            if path.startswith("/eportal/portal/page/loadConfig"):
                return 200, (
                    'dr1002({"code":1,"data":{"program_index":"PROG1","page_index":"PAGE1",'
                    '"login_method":1,"no_filter_accandpwd":"1","account_prefix":"1",'
                    '"ac_logout":"1","register_mode":"1","enable_r3":0,"rcn":"",'
                    '"check_online_method":"1","captcha_enable":0,"enable_slide_verify":"0"}})'
                ).encode("utf-8")
            if path.startswith("/eportal/portal/login?"):
                captured["port"] = port
                captured["path"] = path
                captured["headers"] = headers
                return 200, 'dr1005({"result":1,"msg":"Portal协议认证成功！"})'.encode("utf-8")
            raise AssertionError(f"Unexpected path: {port} {path}")

        live_params = {
            "wlanuserip": "10.16.1.100",
            "wlanuseripv6": "",
            "wlanacname": "",
            "wlanacip": "",
            "mac": "aabbccddeeff",
            "vlan": "0",
        }
        with mock.patch.object(client, "get_network_params", return_value=live_params), \
             mock.patch.object(client, "_portal_http_get", side_effect=fake_get):
            msg = client.login("20240001", "MyP@ss!", device="mobile", operator="cmcc")

        self.assertEqual(msg, "Portal协议认证成功！")
        self.assertEqual(captured["port"], 803)
        qs = urllib.parse.parse_qs(captured["path"].split("?", 1)[1], keep_blank_values=True)
        self.assertEqual(qs["encrypt"][0], "1")
        key = compute_xor_key("10.16.1.100")
        self.assertEqual(self._decrypt_param(qs["terminal_type"][0], key), "2")
        self.assertEqual(self._decrypt_param(qs["mac_type"][0], key), "1")
        self.assertEqual(self._decrypt_param(qs["is_base64encode"][0], key), "1")
        self.assertEqual(self._decrypt_param(qs["program_index"][0], key), "PROG1")
        self.assertEqual(self._decrypt_param(qs["page_index"][0], key), "PAGE1")
        self.assertEqual(self._decrypt_param(qs["wlan_user_mac"][0], key), "aabbccddeeff")
        self.assertEqual(self._decrypt_param(qs["operate"][0], key), "portal_login")
        self.assertEqual(self._decrypt_param(qs["business_type"][0], key), "1")

        dec_account_b64 = self._decrypt_param(qs["user_account"][0], key)
        dec_password_b64 = self._decrypt_param(qs["user_password"][0], key)
        self.assertEqual(base64.b64decode(dec_account_b64).decode("utf-8"), ",1,20240001@cmcc")
        self.assertEqual(base64.b64decode(dec_password_b64).decode("utf-8"), "MyP@ss!")
        self.assertIn("Mobile", captured["headers"]["User-Agent"])

    def test_logout_uses_drcom_placeholder_and_ac_logout(self):
        import urllib.parse
        from dormnet_login.client import CquptClient, compute_xor_key

        client = CquptClient()
        captured = {}

        def fake_get(port, path, headers=None, timeout=None):
            if path == "/a41.js":
                return 200, b"var epHTTPPort=803; var page_data_encrypt='1'; var encryption_type='0';"
            if path.startswith("/eportal/portal/page/loadConfig"):
                return 200, (
                    'dr1002({"code":1,"data":{"program_index":"PROG1","page_index":"PAGE1",'
                    '"login_method":1,"no_filter_accandpwd":"1","account_prefix":"1",'
                    '"ac_logout":"1","register_mode":"1"}})'
                ).encode("utf-8")
            if path.startswith("/eportal/portal/logout?"):
                captured["port"] = port
                captured["path"] = path
                return 200, 'dr1005({"result":1,"msg":"注销成功"})'.encode("utf-8")
            raise AssertionError(f"Unexpected path: {port} {path}")

        live_params = {
            "wlanuserip": "10.16.1.100",
            "wlanuseripv6": "",
            "wlanacname": "",
            "wlanacip": "",
            "mac": "aabbccddeeff",
            "vlan": "0",
        }
        with mock.patch.object(client, "get_network_params", return_value=live_params), \
             mock.patch.object(client, "_portal_http_get", side_effect=fake_get):
            msg = client.logout("", "", device="mobile", operator="cmcc")

        self.assertEqual(msg, "注销成功")
        self.assertEqual(captured["port"], 803)
        qs = urllib.parse.parse_qs(captured["path"].split("?", 1)[1], keep_blank_values=True)
        key = compute_xor_key("10.16.1.100")
        self.assertEqual(self._decrypt_param(qs["user_account"][0], key), "drcom")
        self.assertEqual(self._decrypt_param(qs["user_password"][0], key), "123")
        self.assertEqual(self._decrypt_param(qs["ac_logout"][0], key), "1")
        self.assertEqual(self._decrypt_param(qs["register_mode"][0], key), "1")

    def test_friendly_error_preserves_plaintext_chinese_and_decodes_base64(self):
        import base64
        from dormnet_login.client import CquptClient

        client = CquptClient()
        self.assertEqual(client._friendly_error("密码错误"), "密码错误")
        self.assertEqual(client._friendly_error("", ret_code=2), "终端 IP 已经在线")
        b64_err = base64.b64encode(b"unbind isp uid").decode("ascii")
        self.assertEqual(
            client._friendly_error(b64_err),
            "运营商选择错误，请检查运营商设置",
        )
        over_msg = client._friendly_error(
            "终端数量超限",
            data={"over_mac_list": [{"online_ip": "10.16.1.2", "online_mac": "aabbccddeeff"}]},
        )
        self.assertIn("10.16.1.2", over_msg)

    def test_get_network_params_prefers_live_ip_over_stale_cache(self):
        from dormnet_login.client import CquptClient

        client = CquptClient()
        client.set_cached_params({"wlanuserip": "10.16.46.1", "mac": "11:22:33:44:55:66"})
        with mock.patch.object(
            client,
            "_fetch_chkstatus",
            return_value={"result": 0, "v46ip": "10.16.1.100", "olmac": "aabbccddeeff", "vid": 0},
        ), mock.patch.object(client, "_probe_redirect_params", return_value=None):
            params = client.get_network_params()

        self.assertEqual(params["wlanuserip"], "10.16.1.100")
        self.assertEqual(params["mac"], "aabbccddeeff")


if __name__ == "__main__":
    unittest.main()
