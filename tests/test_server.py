#!/usr/bin/env python3
"""xfce-desktop v0.3.0 全量本地单元测试：
1. plugin.json 严格 schema、版本一致性、openUrls 收窄、零 symlink、零缓存校验；
2. plugin/view/ 严格 CSP 与无 <form> 沙箱审计；
3. 宿主保留词合规门禁（覆盖全部 18 个 MCP 工具 + plugin.json + i18n.json）；
4. netns_proxy 全链路 E2E（0600 Unix Socket、SSRF 防护、CONNECT 头注入拒绝、post-200 无 502、
   UDP/TCP Fake-IP DNS、LRU 淘汰、恶意 DNS 拒绝、显式 SOCKS5/HTTP 代理转发）；
5. probe_exit_ip 四路径测试（direct / HTTP CONNECT auth / SOCKS5 auth / egress.sock）；
6. app_manager 安全校验、尾部 '-' 拒绝、apt-get -s remove 级联卸载拦截、AppImage 隔离安装卸载闭环；
7. server.py MCP stdio 协议（18 工具、timezone/locale、脱敏回显、instance_exit_ip、desktop_logs 等）；
8. scripts/package_release.py 确定性双次打包与校验测试。
"""

import asyncio
import base64
import json
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

ROOT_DIR = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT_DIR / "plugin"
SCRIPTS_DIR = ROOT_DIR / "scripts"
SERVER_PY = PLUGIN_DIR / "server.py"

sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(SCRIPTS_DIR))
import app_manager
import cage_xfce_cli
import netns_proxy
import package_release
import server as srv_mod

ALLOWED_TOP_KEYS = {
    "name", "displayName", "version", "description", "icon",
    "engines", "kind", "permissions", "categories", "platforms",
    "contributes", "activationEvents",
}
ALLOWED_CONTRIBUTES_KEYS = {"mcpServers", "views", "uriHandlers", "settings", "desktopApps"}
ALLOWED_MCP_KEYS = {"id", "command"}
ALLOWED_VIEW_KEYS = {"id", "title", "icon", "entry", "server", "openUrls", "presentation", "width", "height"}
ALLOWED_SETTING_KEYS = {"id", "title", "description", "type", "env", "required", "default", "choices"}
KNOWN_PERMISSIONS = {"files", "commands", "screen", "input", "network"}
KNOWN_CATEGORIES = {"desktop", "developer", "system", "network", "files", "productivity", "example"}

VALID_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
ENGINE_RE = re.compile(r"^(>=|\^)(\d+)\.(\d+)\.(\d+)$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
URL_PORT_RE = re.compile(r"^(\*|\d{1,5})$")
RESERVED_ENV = {"HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "LC_ALL", "TZ"}

def valid_open_url(pattern: str) -> bool:
    if "://" not in pattern or any(ch in pattern for ch in " \t\r\n?#@\\"):
        return False
    scheme, rest = pattern.split("://", 1)
    if "/" not in rest:
        return False
    authority, route = rest.split("/", 1)
    if ":" in authority:
        host, port = authority.split(":", 1)
        if not URL_PORT_RE.match(port):
            return False
    else:
        host = authority
    if scheme == "http":
        if host not in ("127.0.0.1", "localhost"):
            return False
    elif scheme == "https":
        if "." not in host:
            return False
    else:
        return False
    body = route[:-1] if route.endswith("*") else route
    return "*" not in body

def encode_dns_query(domain: str, qtype: int = 1, txid: int = 0x1234) -> bytes:
    header = struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(part)]) + part.encode("ascii") for part in domain.split(".")) + b"\x00"
    return header + qname + struct.pack("!HH", qtype, 1)

def pick_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def pick_free_udp_and_tcp_port() -> int:
    for _ in range(50):
        port = pick_free_tcp_port()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            try:
                u.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("无法分配空闲 UDP+TCP 端口")

class ManifestAndCSPTests(unittest.TestCase):
    def test_manifest_strict_schema_and_version_sync(self):
        manifest_path = PLUGIN_DIR / "plugin.json"
        self.assertTrue(manifest_path.is_file(), "缺少 plugin.json")
        data = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertEqual(set(data.keys()) - ALLOWED_TOP_KEYS, set(), "顶层存在未知字段")
        self.assertEqual(data["name"], "xfce-desktop")
        self.assertRegex(data["name"], VALID_ID_RE)
        self.assertEqual(data["version"], "0.4.0")
        self.assertEqual(srv_mod.PLUGIN_VERSION, data["version"])
        changelog = (ROOT_DIR / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(f"## v{data['version']}", changelog)

        self.assertTrue(data["description"].strip())
        self.assertEqual(data["kind"], "guest")
        self.assertEqual(data["permissions"], [])
        self.assertNotIn("platforms", data)

        for perm in data["permissions"]:
            self.assertIn(perm, KNOWN_PERMISSIONS)
        self.assertLessEqual(len(data.get("categories", [])), 3)
        for cat in data.get("categories", []):
            self.assertIn(cat, KNOWN_CATEGORIES)

        engines = data.get("engines", {})
        self.assertEqual(set(engines.keys()), {"cage"})
        self.assertRegex(engines["cage"], ENGINE_RE)

        icon_file = PLUGIN_DIR / data["icon"]
        self.assertTrue(icon_file.is_file() and not icon_file.is_symlink())

        contributes = data["contributes"]
        self.assertEqual(set(contributes.keys()) - ALLOWED_CONTRIBUTES_KEYS, set())

        servers = contributes.get("mcpServers", [])
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0]["command"], ["python3", "-B", "server.py"])
        server_ids = set()
        for srv in servers:
            self.assertEqual(set(srv.keys()) - ALLOWED_MCP_KEYS, set())
            self.assertRegex(srv["id"], VALID_ID_RE)
            self.assertTrue(srv["command"])
            server_ids.add(srv["id"])

        views = contributes.get("views", [])
        self.assertEqual(len(views), 1)
        view = views[0]
        self.assertEqual(set(view.keys()) - ALLOWED_VIEW_KEYS, set())
        self.assertRegex(view["id"], VALID_ID_RE)
        self.assertIn(view["server"], server_ids)
        self.assertNotIn("presentation", view, "v0.3.0 不应设置冗余 presentation 字段")
        self.assertEqual(view.get("openUrls"), ["http://127.0.0.1:*/viewer.html"])
        entry_file = PLUGIN_DIR / view["entry"]
        self.assertTrue(entry_file.is_file() and not entry_file.is_symlink())
        for pattern in view.get("openUrls", []):
            self.assertTrue(valid_open_url(pattern), f"非法 openUrls 模式: {pattern}")

        for setting in contributes.get("settings", []):
            self.assertEqual(set(setting.keys()) - ALLOWED_SETTING_KEYS, set())
            self.assertRegex(setting["id"], VALID_ID_RE)
            self.assertRegex(setting["env"], ENV_RE)
            self.assertNotIn(setting["env"], RESERVED_ENV)
            self.assertFalse(setting["env"].startswith(("LD_", "DYLD_")))

    def test_no_symlinks_or_caches_in_plugin_dir(self):
        for path in PLUGIN_DIR.rglob("*"):
            self.assertFalse(path.is_symlink(), f"插件目录严禁符号链接: {path}")
            self.assertNotEqual(path.name, "__pycache__", f"插件目录不应残留缓存目录: {path}")
            self.assertFalse(path.name.endswith((".pyc", ".pyo")), f"插件目录不应残留字节码: {path}")
            self.assertNotEqual(path.name, ".DS_Store", f"插件目录不应残留 .DS_Store: {path}")

    def test_view_strict_csp_and_no_form_compliance(self):
        html = (PLUGIN_DIR / "view" / "index.html").read_text(encoding="utf-8")
        inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
        self.assertEqual(inline_scripts, [], f"发现内联脚本违反 CSP: {inline_scripts}")
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, flags=re.IGNORECASE), "发现内联事件处理器")
        self.assertIsNone(re.search(r"""\b(?:src|href|action)\s*=\s*['"]https?://""", html, flags=re.IGNORECASE), "视图 HTML 不允许外链资源")
        self.assertIsNone(re.search(r"<\s*form\b", html, flags=re.IGNORECASE), "视图 HTML 严禁 <form>（sandbox 禁用了 allow-forms）")
        self.assertIsNone(re.search(r"""type\s*=\s*['"]submit['"]""", html, flags=re.IGNORECASE), "视图 HTML 严禁 type=submit")
        self.assertIn('class="more-box"', html, "v0.4.0 视图应使用渐进披露折叠框 .more-box")
        self.assertIn('id="btn-export-config"', html, "v0.4.0 视图应提供导出配置 JSON 按钮")

        app_js = (PLUGIN_DIR / "view" / "app.js").read_text(encoding="utf-8")
        self.assertIn('"ui/initialize"', app_js, "app.js 必须调用官方宿主协议方法 ui/initialize")
        self.assertIn("protocolVersion: 1", app_js, "app.js 必须传递 protocolVersion: 1")
        self.assertNotIn('"ui/init"', app_js, "app.js 不得使用错误方法名 ui/init")
        for forbidden in ("fetch(", "new WebSocket(", "XMLHttpRequest", "EventSource", "eval(", 'createElement("form")', "createElement('form')", 'addEventListener("submit"', "addEventListener('submit'", 'type = "submit"', "type = 'submit'"):
            self.assertNotIn(forbidden, app_js, f"app.js 包含违禁调用或表单提交: {forbidden}")

        css = (PLUGIN_DIR / "view" / "style.css").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"""url\(\s*['"]?https?://""", css, flags=re.IGNORECASE), "视图 CSS 不允许外链资源")

    def test_mcp_tools_and_manifest_wording(self):
        reserved_words = ("cage", "guest", "virtual machine", "vm", "虚拟机", "客机")

        def check_text(text: str) -> str | None:
            lower = text.lower()
            fields = re.split(r"[^a-z0-9\u0080-\uffff]+", lower)
            for word in reserved_words:
                if " " in word or ord(word[0]) >= 0x80:
                    if word in lower:
                        return word
                elif word in fields:
                    return word
            return None

        self.assertEqual(len(srv_mod.TOOLS), 24)
        model_tools = [t for t in srv_mod.TOOLS if "model" in (t.get("_meta", {}).get("ui", {}).get("visibility") or [])]
        app_only_tools = [t for t in srv_mod.TOOLS if t.get("_meta", {}).get("ui", {}).get("visibility") == ["app"]]
        self.assertEqual(
            {t["name"] for t in model_tools},
            {"desktop_status", "desktop_up", "desktop_down", "desktop_app", "desktop_apply", "desktop_diagnose"},
        )
        self.assertEqual(len(app_only_tools), 18)
        for tool in model_tools:
            self.assertIsInstance(tool.get("annotations"), dict, f"模型工具 {tool['name']} 必须附带 MCP annotations")
            self.assertTrue(tool["annotations"].get("title"), f"模型工具 {tool['name']} 缺少 annotations.title")

        for tool in srv_mod.TOOLS:
            ann = tool.get("annotations") or {}
            blob = " ".join([
                tool.get("name", ""),
                tool.get("title", ""),
                tool.get("description", ""),
                ann.get("title", ""),
                json.dumps(tool.get("inputSchema", {}), ensure_ascii=False),
                json.dumps(tool.get("outputSchema", {}), ensure_ascii=False),
            ])
            hit = check_text(blob)
            self.assertIsNone(hit, f"MCP tool {tool['name']} 包含保留词 {hit!r}")

        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        manifest_texts = [
            manifest.get("displayName", ""),
            manifest.get("description", ""),
            *[v.get("title", "") for v in manifest.get("contributes", {}).get("views", [])],
            *[f"{s.get('title', '')} {s.get('description', '')}" for s in manifest.get("contributes", {}).get("settings", [])],
        ]
        for text in manifest_texts:
            hit = check_text(text)
            self.assertIsNone(hit, f"plugin.json 包含保留词 {hit!r}: {text}")

        required_locales = (
            "zh-CN", "zh-TW", "ru", "ar", "fa", "ko", "es", "my",
            "be", "ps", "prs", "am", "so", "ti", "fr",
        )
        i18n = json.loads((PLUGIN_DIR / "i18n.json").read_text(encoding="utf-8"))
        missing_locales = [code for code in required_locales if code not in i18n]
        self.assertEqual(missing_locales, [], f"i18n.json 缺少官方市场必需语言: {missing_locales}")
        for lang, entry in i18n.items():
            self.assertTrue(set(entry.keys()).issubset({"displayName", "description"}))
            self.assertTrue(entry.get("description", "").strip())
            self.assertLessEqual(len(entry.get("displayName", "")), 80)
            self.assertLessEqual(len(entry.get("description", "")), 600)
            for field in ("displayName", "description"):
                hit = check_text(entry.get(field, ""))
                self.assertIsNone(hit, f"i18n.json[{lang}].{field} 包含保留词 {hit!r}")

class NetnsProxyUnitTests(unittest.TestCase):
    def test_mask_parse_and_host_validation(self):
        cfg = netns_proxy.parse_proxy_url("socks5h://alice:s3cr3t@10.0.0.2:1080")
        self.assertEqual((cfg.scheme, cfg.host, cfg.port, cfg.username, cfg.password), ("socks5h", "10.0.0.2", 1080, "alice", "s3cr3t"))
        masked = netns_proxy.mask_proxy_url("socks5h://alice:s3cr3t@10.0.0.2:1080")
        self.assertEqual(masked, "socks5h://alice:***@10.0.0.2:1080")
        self.assertNotIn("s3cr3t", masked)
        self.assertEqual(netns_proxy.mask_proxy_url("http://127.0.0.1:8080"), "http://127.0.0.1:8080")
        for bad in (
            "ftp://1.2.3.4:21",
            "http://127.0.0.1:8080\nX-Inject: 1",
            "http://127.0.0.1:8080/path?x=1",
            "http://127.0.0.1:8080#frag",
        ):
            with self.assertRaises(ValueError):
                netns_proxy.parse_proxy_url(bad)

        # 目标主机头注入与本地 SSRF 防护
        for bad_host in ("evil.com\r\nX-Test: 1", "bad host.com", "a..b.com", "-bad.com"):
            with self.assertRaises(ValueError):
                netns_proxy.validate_target_host(bad_host, block_local_ip=True)
        for ssrf_ip in ("127.0.0.1", "169.254.169.254", "198.19.0.5", "::1", "localhost"):
            with self.assertRaises(ValueError):
                netns_proxy.validate_target_host(ssrf_ip, block_local_ip=True)
        self.assertEqual(netns_proxy.validate_target_host("api.example.com", block_local_ip=True), "api.example.com")

    def test_fake_ip_dns_codec_lru_and_malformed(self):
        table = netns_proxy.FakeIPTable(max_entries=2)
        ip1 = table.allocate("one.example")
        ip2 = table.allocate("two.example")
        self.assertEqual(table.lookup(ip1), "one.example")  # 刷新 one.example 为最近使用
        ip3 = table.allocate("three.example")  # 应淘汰 two.example
        self.assertIsNone(table.lookup(ip2))
        self.assertEqual(table.lookup(ip1), "one.example")
        self.assertEqual(table.lookup(ip3), "three.example")

        # 正常 A / localhost / AAAA
        q_a = encode_dns_query("example.org", qtype=1, txid=0x4321)
        r_a = netns_proxy.build_dns_response(q_a, table)
        assert r_a is not None
        txid, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", r_a[:12])
        self.assertEqual((txid, qd, an, ns, ar), (0x4321, 1, 1, 0, 0))
        self.assertTrue(flags & 0x8000)
        self.assertTrue(socket.inet_ntoa(r_a[-4:]).startswith("198.19."))

        r_loc = netns_proxy.build_dns_response(encode_dns_query("localhost", qtype=1), table)
        assert r_loc is not None
        self.assertEqual(socket.inet_ntoa(r_loc[-4:]), "127.0.0.1")

        r_aaaa = netns_proxy.build_dns_response(encode_dns_query("example.org", qtype=28), table)
        assert r_aaaa is not None
        self.assertEqual(struct.unpack("!HHHHHH", r_aaaa[:12])[3], 0)

        # 畸形 DNS 报文（截断 / 压缩指针 / 含空格）必须返回 None
        self.assertIsNone(netns_proxy.build_dns_response(b"\x00\x01", table))
        bad_ptr = struct.pack("!HHHHHH", 1, 0x0100, 1, 0, 0, 0) + b"\xc0\x0c\x00\x01\x00\x01"
        self.assertIsNone(netns_proxy.build_dns_response(bad_ptr, table))
        bad_space = struct.pack("!HHHHHH", 1, 0x0100, 1, 0, 0, 0) + b"\x05a b c\x00\x00\x01\x00\x01"
        self.assertIsNone(netns_proxy.build_dns_response(bad_space, table))

    def test_egress_and_relay_full_loopback_e2e(self):
        async def scenario():
            # 1. Echo 靶机（带可选 HTTP 响应）
            async def echo_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                data = await r.read(2048)
                if data.startswith(b"GET /plain"):
                    body = b"PLAIN_HTTP_OK"
                    w.write(
                        b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode()
                        + b"\r\nConnection: close\r\n\r\n" + body
                    )
                else:
                    w.write(b"ECHO:" + data)
                await w.drain()
                w.close()

            echo_srv = await asyncio.start_server(echo_handler, "127.0.0.1", 0)
            echo_port = echo_srv.sockets[0].getsockname()[1]

            # 2. Mock SOCKS5 认证上游代理
            seen_targets: list[str] = []
            async def socks5_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                try:
                    ver, nm = await r.readexactly(2)
                    methods = await r.readexactly(nm)
                    assert ver == 5 and 2 in methods
                    w.write(b"\x05\x02")
                    await w.drain()
                    aver, ulen = await r.readexactly(2)
                    user = (await r.readexactly(ulen)).decode()
                    plen = (await r.readexactly(1))[0]
                    pw = (await r.readexactly(plen)).decode()
                    assert (aver, user, pw) == (1, "us5", "ps5")
                    w.write(b"\x01\x00")
                    await w.drain()
                    ver, cmd, _, atyp = await r.readexactly(4)
                    assert (ver, cmd, atyp) == (5, 1, 3)
                    dlen = (await r.readexactly(1))[0]
                    domain = (await r.readexactly(dlen)).decode()
                    port = int.from_bytes(await r.readexactly(2), "big")
                    seen_targets.append(f"{domain}:{port}")
                    tr, tw = await asyncio.open_connection("127.0.0.1", echo_port)
                    w.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", echo_port))
                    await w.drain()
                    await netns_proxy._pipe_bidirectional(r, w, tr, tw)
                    tw.close()
                except asyncio.IncompleteReadError:
                    pass
                finally:
                    w.close()

            s5_srv = await asyncio.start_server(socks5_handler, "127.0.0.1", 0)
            s5_port = s5_srv.sockets[0].getsockname()[1]

            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                egress_sock = str(tmp_p / "egress.sock")
                egress_ready = str(tmp_p / "egress.ready")
                relay_ready = str(tmp_p / "relay.ready")
                stop_ev = asyncio.Event()

                dns_port = pick_free_udp_and_tcp_port()
                redir_port = pick_free_tcp_port()
                proxy_port = pick_free_tcp_port()

                egress_task = asyncio.create_task(
                    netns_proxy.run_egress_server(
                        egress_sock,
                        f"socks5h://us5:ps5@127.0.0.1:{s5_port}",
                        ready_file=egress_ready,
                        stop_event=stop_ev,
                    )
                )
                for _ in range(50):
                    if Path(egress_ready).is_file():
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(Path(egress_ready).is_file())
                mode = stat.S_IMODE(os.stat(egress_sock).st_mode)
                self.assertEqual(mode, 0o600, f"egress.sock 权限必须为 0600，实际 {oct(mode)}")

                relay_task = asyncio.create_task(
                    netns_proxy.run_relay_server(
                        egress_sock,
                        dns_port=dns_port,
                        redir_port=redir_port,
                        proxy_port=proxy_port,
                        ready_file=relay_ready,
                        stop_event=stop_ev,
                    )
                )
                for _ in range(50):
                    if Path(relay_ready).is_file():
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(Path(relay_ready).is_file())

                try:
                    # A. SSRF 阻断测试：直连 127.0.0.1 必须返回 403 Forbidden
                    ur, uw = await asyncio.open_unix_connection(egress_sock)
                    uw.write(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
                    await uw.drain()
                    resp_ssrf = await ur.readuntil(b"\r\n\r\n")
                    self.assertIn(b"403 Forbidden", resp_ssrf)
                    uw.close()

                    # B. 头注入拒绝测试
                    ur2, uw2 = await asyncio.open_unix_connection(egress_sock)
                    uw2.write(b"CONNECT evil.test\r\nInject:1:80 HTTP/1.1\r\n\r\n")
                    await uw2.drain()
                    resp_inj = await ur2.readuntil(b"\r\n\r\n")
                    self.assertTrue(b"400 Bad Request" in resp_inj or b"403 Forbidden" in resp_inj)
                    uw2.close()

                    # C. 正常 tunnel 升级后对端断开，绝不可再注入 502 垃圾字节
                    ur3, uw3 = await asyncio.open_unix_connection(egress_sock)
                    uw3.write(f"CONNECT clean.test:{echo_port} HTTP/1.1\r\nHost: clean.test\r\n\r\n".encode())
                    await uw3.drain()
                    hdr3 = await ur3.readuntil(b"\r\n\r\n")
                    self.assertIn(b"200 Connection Established", hdr3)
                    uw3.write(b"payload-1")
                    uw3.write_eof()
                    await uw3.drain()
                    body3 = await ur3.read(1024)
                    self.assertEqual(body3, b"ECHO:payload-1")
                    self.assertNotIn(b"502 Bad Gateway", body3)
                    uw3.close()

                    # D. Relay UDP Fake-IP DNS 查询（放到工作线程避免阻塞同事件循环）
                    def _udp_query() -> bytes:
                        udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        udp_sock.settimeout(2.0)
                        try:
                            udp_sock.sendto(encode_dns_query("udp.demo.test", 1, 0x1111), ("127.0.0.1", dns_port))
                            reply, _ = udp_sock.recvfrom(512)
                            return reply
                        finally:
                            udp_sock.close()

                    udp_reply = await asyncio.to_thread(_udp_query)
                    udp_fake_ip = socket.inet_ntoa(udp_reply[-4:])
                    self.assertTrue(udp_fake_ip.startswith("198.19."))

                    # E. Relay TCP Fake-IP DNS 查询
                    dr, dw = await asyncio.open_connection("127.0.0.1", dns_port)
                    q_tcp = encode_dns_query("tcp.demo.test", 1, 0x2222)
                    dw.write(struct.pack("!H", len(q_tcp)) + q_tcp)
                    await dw.drain()
                    rlen = int.from_bytes(await dr.readexactly(2), "big")
                    tcp_reply = await dr.readexactly(rlen)
                    tcp_fake_ip = socket.inet_ntoa(tcp_reply[-4:])
                    self.assertTrue(tcp_fake_ip.startswith("198.19."))
                    dw.close()

                    # F. Relay 显式 SOCKS5 入口（携带 Fake-IP 应自动反查还原为域名）
                    pr, pw = await asyncio.open_connection("127.0.0.1", proxy_port)
                    pw.write(b"\x05\x01\x00")
                    await pw.drain()
                    self.assertEqual(await pr.readexactly(2), b"\x05\x00")
                    pw.write(b"\x05\x01\x00\x01" + socket.inet_aton(udp_fake_ip) + struct.pack("!H", echo_port))
                    await pw.drain()
                    self.assertEqual((await pr.readexactly(10))[:2], b"\x05\x00")
                    pw.write(b"via-relay-s5")
                    pw.write_eof()
                    await pw.drain()
                    self.assertEqual(await pr.read(128), b"ECHO:via-relay-s5")
                    pw.close()
                    self.assertIn(f"udp.demo.test:{echo_port}", seen_targets)

                    # G. Relay 显式 HTTP CONNECT 入口
                    hr, hw = await asyncio.open_connection("127.0.0.1", proxy_port)
                    hw.write(f"CONNECT {tcp_fake_ip}:{echo_port} HTTP/1.1\r\nHost: {tcp_fake_ip}\r\n\r\n".encode())
                    await hw.drain()
                    self.assertIn(b"200 Connection Established", await hr.readuntil(b"\r\n\r\n"))
                    hw.write(b"via-relay-connect")
                    hw.write_eof()
                    await hw.drain()
                    self.assertEqual(await hr.read(128), b"ECHO:via-relay-connect")
                    hw.close()
                    self.assertIn(f"tcp.demo.test:{echo_port}", seen_targets)

                    # H. Relay 显式普通 HTTP 代理转发
                    gr, gw = await asyncio.open_connection("127.0.0.1", proxy_port)
                    gw.write(
                        f"GET http://plain.demo.test:{echo_port}/plain HTTP/1.1\r\n"
                        f"Host: plain.demo.test:{echo_port}\r\nProxy-Connection: keep-alive\r\n\r\n".encode()
                    )
                    await gw.drain()
                    plain_resp = await gr.read(1024)
                    self.assertIn(b"PLAIN_HTTP_OK", plain_resp)
                    gw.close()
                    self.assertIn(f"plain.demo.test:{echo_port}", seen_targets)
                finally:
                    stop_ev.set()
                    await asyncio.gather(egress_task, relay_task)
                    echo_srv.close()
                    s5_srv.close()
                    await asyncio.gather(echo_srv.wait_closed(), s5_srv.wait_closed())

        asyncio.run(scenario())

    def test_probe_exit_ip_all_four_routes(self):
        async def scenario():
            # 本地 GeoIP 模拟服务（支持普通 JSON 与 chunked 响应）
            geo_payload = json.dumps({
                "ip": "203.0.113.42",
                "country": "Japan",
                "country_code": "JP",
                "region": "Tokyo",
                "city": "Tokyo",
                "connection": {"isp": "MockISP"},
            }).encode("utf-8")

            async def geo_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                raw = await r.readuntil(b"\r\n\r\n")
                first = raw.split(b"\r\n", 1)[0]
                if b"/chunked" in first:
                    chunk = f"{len(geo_payload):x}\r\n".encode("ascii") + geo_payload + b"\r\n0\r\n\r\n"
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n" + chunk)
                else:
                    w.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                        + str(len(geo_payload)).encode()
                        + b"\r\nConnection: close\r\n\r\n"
                        + geo_payload
                    )
                await w.drain()
                w.close()

            geo_srv = await asyncio.start_server(geo_handler, "127.0.0.1", 0)
            geo_port = geo_srv.sockets[0].getsockname()[1]

            expected_basic = "Basic " + base64.b64encode(b"hu:hp").decode("ascii")
            async def http_proxy_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                raw = await r.readuntil(b"\r\n\r\n")
                text = raw.decode("ascii")
                assert f"Proxy-Authorization: {expected_basic}" in text
                tr, tw = await asyncio.open_connection("127.0.0.1", geo_port)
                w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await w.drain()
                await netns_proxy._pipe_bidirectional(r, w, tr, tw)
                tw.close()
                w.close()

            http_srv = await asyncio.start_server(http_proxy_handler, "127.0.0.1", 0)
            http_port = http_srv.sockets[0].getsockname()[1]

            async def socks5_proxy_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                try:
                    ver, nm = await r.readexactly(2)
                    await r.readexactly(nm)
                    w.write(b"\x05\x02")
                    await w.drain()
                    aver, ulen = await r.readexactly(2)
                    user = (await r.readexactly(ulen)).decode()
                    plen = (await r.readexactly(1))[0]
                    pw = (await r.readexactly(plen)).decode()
                    assert (aver, user, pw) == (1, "su", "sp99")
                    w.write(b"\x01\x00")
                    await w.drain()
                    ver, cmd, _, atyp = await r.readexactly(4)
                    assert (ver, cmd, atyp) == (5, 1, 3)
                    dlen = (await r.readexactly(1))[0]
                    await r.readexactly(dlen + 2)
                    tr, tw = await asyncio.open_connection("127.0.0.1", geo_port)
                    w.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", geo_port))
                    await w.drain()
                    await netns_proxy._pipe_bidirectional(r, w, tr, tw)
                    tw.close()
                except asyncio.IncompleteReadError:
                    pass
                finally:
                    w.close()

            s5_srv = await asyncio.start_server(socks5_proxy_handler, "127.0.0.1", 0)
            s5_port = s5_srv.sockets[0].getsockname()[1]

            with tempfile.TemporaryDirectory() as tmp:
                egress_sock = str(Path(tmp) / "egress.sock")
                egress_ready = str(Path(tmp) / "egress.ready")
                stop_ev = asyncio.Event()
                egress_task = asyncio.create_task(
                    netns_proxy.run_egress_server(
                        egress_sock,
                        f"socks5h://su:sp99@127.0.0.1:{s5_port}",
                        ready_file=egress_ready,
                        stop_event=stop_ev,
                    )
                )
                for _ in range(50):
                    if Path(egress_ready).is_file():
                        break
                    await asyncio.sleep(0.05)

                try:
                    # 1. direct（含 chunked 解码）
                    r_direct = await netns_proxy._probe_exit_ip_async(
                        endpoints=[("mock-direct", f"http://127.0.0.1:{geo_port}/chunked")]
                    )
                    self.assertTrue(r_direct["ok"])
                    self.assertEqual(r_direct["via"], "direct")
                    self.assertEqual(r_direct["ip"], "203.0.113.42")
                    self.assertEqual(r_direct["location"], "Tokyo, Japan (JP)")
                    self.assertEqual(r_direct["org"], "MockISP")

                    # 2. HTTP CONNECT auth proxy
                    r_http = await netns_proxy._probe_exit_ip_async(
                        proxy_url=f"http://hu:hp@127.0.0.1:{http_port}",
                        endpoints=[("mock-http", f"http://geo.mock.test:{geo_port}/")],
                    )
                    self.assertTrue(r_http["ok"])
                    self.assertEqual(r_http["via"], "proxy_url")
                    self.assertEqual(r_http["ip"], "203.0.113.42")
                    self.assertNotIn("hp", json.dumps(r_http))

                    # 3. SOCKS5 auth proxy
                    r_s5 = await netns_proxy._probe_exit_ip_async(
                        proxy_url=f"socks5h://su:sp99@127.0.0.1:{s5_port}",
                        endpoints=[("mock-s5", f"http://geo.mock.test:{geo_port}/")],
                    )
                    self.assertTrue(r_s5["ok"])
                    self.assertEqual(r_s5["via"], "proxy_url")
                    self.assertEqual(r_s5["ip"], "203.0.113.42")
                    self.assertNotIn("sp99", json.dumps(r_s5))

                    # 4. netns egress Unix Socket
                    r_egress = await netns_proxy._probe_exit_ip_async(
                        proxy_url=f"socks5h://su:sp99@127.0.0.1:{s5_port}",
                        egress_sock=egress_sock,
                        endpoints=[("mock-egress", f"http://geo.mock.test:{geo_port}/")],
                    )
                    self.assertTrue(r_egress["ok"])
                    self.assertEqual(r_egress["via"], "netns_egress")
                    self.assertEqual(r_egress["ip"], "203.0.113.42")
                    self.assertNotIn("sp99", json.dumps(r_egress))
                finally:
                    stop_ev.set()
                    await egress_task
                    geo_srv.close()
                    http_srv.close()
                    s5_srv.close()
                    await asyncio.gather(geo_srv.wait_closed(), http_srv.wait_closed(), s5_srv.wait_closed())

        asyncio.run(scenario())

    def test_egress_and_relay_fast_shutdown_with_active_connections(self):
        """回归验证：Python 3.13 下存在活跃长连接时，stop_event 触发必须在 2 秒内完成退出。"""
        async def scenario():
            hold_ev = asyncio.Event()

            async def hanging_target(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                try:
                    await hold_ev.wait()
                finally:
                    w.close()

            target_srv = await asyncio.start_server(hanging_target, "127.0.0.1", 0)
            target_port = target_srv.sockets[0].getsockname()[1]

            async def s5_proxy(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                tw = None
                try:
                    ver, nm = await r.readexactly(2)
                    await r.readexactly(nm)
                    w.write(b"\x05\x00")
                    await w.drain()
                    ver, cmd, _, atyp = await r.readexactly(4)
                    if atyp == 3:
                        dlen = (await r.readexactly(1))[0]
                        await r.readexactly(dlen + 2)
                    tr, tw = await asyncio.open_connection("127.0.0.1", target_port)
                    w.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", target_port))
                    await w.drain()
                    await netns_proxy._pipe_bidirectional(r, w, tr, tw)
                except (asyncio.IncompleteReadError, OSError):
                    pass
                finally:
                    if tw is not None:
                        tw.close()
                    w.close()

            s5_srv = await asyncio.start_server(s5_proxy, "127.0.0.1", 0)
            s5_port = s5_srv.sockets[0].getsockname()[1]

            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                egress_sock = str(tmp_p / "egress.sock")
                egress_ready = str(tmp_p / "egress.ready")
                relay_ready = str(tmp_p / "relay.ready")
                stop_ev = asyncio.Event()

                dns_port = pick_free_udp_and_tcp_port()
                redir_port = pick_free_tcp_port()
                proxy_port = pick_free_tcp_port()

                egress_task = asyncio.create_task(
                    netns_proxy.run_egress_server(
                        egress_sock,
                        f"socks5h://127.0.0.1:{s5_port}",
                        ready_file=egress_ready,
                        stop_event=stop_ev,
                    )
                )
                for _ in range(50):
                    if Path(egress_ready).is_file():
                        break
                    await asyncio.sleep(0.05)

                relay_task = asyncio.create_task(
                    netns_proxy.run_relay_server(
                        egress_sock,
                        dns_port=dns_port,
                        redir_port=redir_port,
                        proxy_port=proxy_port,
                        ready_file=relay_ready,
                        stop_event=stop_ev,
                    )
                )
                for _ in range(50):
                    if Path(relay_ready).is_file():
                        break
                    await asyncio.sleep(0.05)

                # 建立一条保持打开不关闭的活跃隧道连接（relay -> egress -> s5 -> hanging_target）
                cr, cw = await asyncio.open_connection("127.0.0.1", proxy_port)
                try:
                    cw.write(f"CONNECT hold.demo.test:{target_port} HTTP/1.1\r\nHost: hold.demo.test\r\n\r\n".encode())
                    await cw.drain()
                    hdr = await cr.readuntil(b"\r\n\r\n")
                    self.assertIn(b"200 Connection Established", hdr)

                    # 在客户端仍持有长连接的情况下触发停止，必须在 2 秒内完成退出
                    stop_ev.set()
                    await asyncio.wait_for(asyncio.gather(egress_task, relay_task), timeout=2.0)
                finally:
                    cw.close()
                    hold_ev.set()
                    s5_srv.close()
                    target_srv.close()
                    await asyncio.gather(s5_srv.wait_closed(), target_srv.wait_closed())

        asyncio.run(scenario())

class AppManagerUnitTests(unittest.TestCase):
    def test_validation_trailing_dash_and_cascade_protection(self):
        self.assertEqual(app_manager.validate_apt_packages(["mousepad", "vlc", "mousepad"]), ["mousepad", "vlc"])
        for bad_pkg in ("BAD_PKG", "xfce4-", "mousepad-", "-foo", "foo--bar"):
            with self.assertRaises(ValueError):
                app_manager.validate_apt_package(bad_pkg)
        with self.assertRaises(ValueError):
            app_manager.validate_install_source("http://insecure.example.com/a.deb")
        with self.assertRaises(ValueError):
            app_manager.validate_install_source("/tmp/../etc/passwd")
        self.assertEqual(
            app_manager.sanitize_source_for_log("https://tok:secret@dl.example.com/app.deb?sig=abc"),
            "https://dl.example.com/app.deb?<redacted>",
        )
        self.assertTrue(app_manager.is_protected_apt_package("xfce4-session"))
        self.assertTrue(app_manager.is_protected_apt_package("tigervnc-standalone-server"))
        self.assertTrue(app_manager.is_protected_apt_package("iptables"))
        self.assertFalse(app_manager.is_protected_apt_package("mousepad"))

        # 模拟 apt-get -s remove 发现级联移除 xfce4-panel，必须拦截
        fake_sim = subprocess.CompletedProcess(
            args=["apt-get", "-s", "remove", "--", "libhelper"],
            returncode=0,
            stdout="Reading package lists...\nRemv libhelper [1.0]\nRemv xfce4-panel [4.18]\n",
            stderr="",
        )
        with mock.patch.object(app_manager.shutil, "which", return_value="/usr/bin/apt-get"), \
             mock.patch.object(app_manager.subprocess, "run", return_value=fake_sim):
            with self.assertRaises(ValueError) as ctx:
                app_manager.verify_apt_removal_safe("libhelper")
            self.assertIn("级联移除", str(ctx.exception))

    def test_local_appimage_install_env_and_uninstall_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            runtime_dir = tmp_p / "run"
            target_home = tmp_p / "home"
            src_app = tmp_p / "sample.AppImage"
            src_app.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

            jdir = runtime_dir / "jobs" / "abcd1234"
            jdir.mkdir(parents=True)
            (jdir / "output.log").write_text("", encoding="utf-8")
            (jdir / "meta.json").write_text(json.dumps({
                "job_id": "abcd1234",
                "action": "install",
                "kind": "appimage",
                "summary": "install sample",
                "status": "running",
                "params": {"name": "sampleapp", "source": str(src_app), "target_home": str(target_home), "no_sandbox": False},
                "created_at": 1,
            }), encoding="utf-8")
            rc = app_manager.execute_job_dir(jdir)
            self.assertEqual(rc, 0)
            st = app_manager.read_job_status(runtime_dir, "abcd1234")
            self.assertEqual(st["status"], "succeeded")

            desktop_file = target_home / ".local" / "share" / "applications" / "cage-app-sampleapp.desktop"
            desktop_text = desktop_file.read_text(encoding="utf-8")
            self.assertIn("APPIMAGE_EXTRACT_AND_RUN=1", desktop_text)
            self.assertNotIn("--no-sandbox", desktop_text)

            managed = app_manager.list_managed_apps(target_home)
            self.assertEqual(len(managed["appimages"]), 1)
            self.assertEqual(managed["appimages"][0]["slug"], "sampleapp")

            jdir2 = runtime_dir / "jobs" / "ef567890"
            jdir2.mkdir(parents=True)
            (jdir2 / "output.log").write_text("", encoding="utf-8")
            (jdir2 / "meta.json").write_text(json.dumps({
                "job_id": "ef567890",
                "action": "uninstall",
                "kind": "appimage",
                "summary": "uninstall sample",
                "status": "running",
                "params": {"target": "sampleapp", "target_home": str(target_home)},
                "created_at": 2,
            }), encoding="utf-8")
            rc2 = app_manager.execute_job_dir(jdir2)
            self.assertEqual(rc2, 0)
            self.assertEqual(app_manager.list_managed_apps(target_home)["appimages"], [])

class MCPServerProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env = os.environ.copy()
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.env["XFCE_PLUGIN_DATA_DIR"] = str(Path(self.tmpdir.name) / "data")
        self.env["XFCE_PLUGIN_RUNTIME_DIR"] = str(Path(self.tmpdir.name) / "run")
        self.env["XFCE_PLUGIN_CTRL_DIR"] = str(Path(self.tmpdir.name) / "ctrl")
        self.env["XFCE_DEFAULT_RESOLUTION"] = "1440x900"
        self.env["XFCE_DEFAULT_PROXY"] = ""
        self.proc = subprocess.Popen(
            [sys.executable, "-B", str(SERVER_PY)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self.env,
        )
        self.req_id = 0

    def tearDown(self):
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        self.tmpdir.cleanup()

    def rpc(self, method: str, params: dict | None = None) -> dict:
        self.req_id += 1
        payload = {"jsonrpc": "2.0", "id": self.req_id, "method": method}
        if params is not None:
            payload["params"] = params
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        self.assertTrue(line, "server.py 未返回响应")
        return json.loads(line)

    def test_mcp_v03_tools_timezone_locale_and_secret_masking(self):
        init = self.rpc("initialize", {"protocolVersion": "2024-11-05"})
        self.assertEqual(init["result"]["serverInfo"]["version"], "0.4.0")

        tools_list = self.rpc("tools/list")["result"]["tools"]
        tools = {t["name"] for t in tools_list}
        expected_tools = {
            "desktop_status", "desktop_up", "desktop_down", "desktop_app", "desktop_apply", "desktop_diagnose",
            "desktop_overview", "desktop_start", "desktop_stop", "desktop_resize", "desktop_logs",
            "instance_create", "instance_update", "instance_delete",
            "proxy_test", "instance_exit_ip", "deps_install",
            "apps_list", "apps_launch", "apps_managed",
            "apps_install", "apps_uninstall", "jobs_list", "job_status",
        }
        self.assertEqual(tools, expected_tools)

        ov = self.rpc("tools/call", {"name": "desktop_overview", "arguments": {}})["result"]["structuredContent"]
        self.assertEqual(ov["version"], "0.4.0")

        st = self.rpc("tools/call", {"name": "desktop_status", "arguments": {}})["result"]["structuredContent"]
        self.assertEqual(st["version"], "0.4.0")
        self.assertIn("dependencies_ready", st)
        self.assertIn("hints", st)

        bad_netns = self.rpc("tools/call", {
            "name": "instance_create",
            "arguments": {"name": "无代理强隔离", "network_mode": "netns_proxy", "proxy_url": ""},
        })["result"]
        self.assertTrue(bad_netns.get("isError"))

        created = self.rpc("tools/call", {
            "name": "instance_create",
            "arguments": {
                "name": "强隔离工作区",
                "network_mode": "netns_proxy",
                "proxy_url": "socks5h://bob:topsecret99@127.0.0.1:1080",
                "timezone": "Asia/Tokyo",
                "locale": "en_US.UTF-8",
            },
        })["result"]
        self.assertFalse(created.get("isError", False))
        inst = created["structuredContent"]
        self.assertEqual(inst["network_mode"], "netns_proxy")
        self.assertEqual(inst["proxy_url"], "socks5h://bob:***@127.0.0.1:1080")
        self.assertEqual(inst["timezone"], "Asia/Tokyo")
        self.assertEqual(inst["locale"], "en_US.UTF-8")
        self.assertNotIn("topsecret99", json.dumps(created))

        updated = self.rpc("tools/call", {
            "name": "instance_update",
            "arguments": {
                "instance_id": inst["id"],
                "name": "强隔离工作区-改名",
                "proxy_url": "socks5h://bob:***@127.0.0.1:1080",
                "timezone": "America/New_York",
            },
        })["result"]["structuredContent"]
        self.assertEqual(updated["name"], "强隔离工作区-改名")
        self.assertEqual(updated["timezone"], "America/New_York")
        reg_raw = json.loads((Path(self.env["XFCE_PLUGIN_DATA_DIR"]) / "instances.json").read_text(encoding="utf-8"))
        self.assertEqual(reg_raw["instances"][0]["proxy_url"], "socks5h://bob:topsecret99@127.0.0.1:1080")

        blocked = self.rpc("tools/call", {
            "name": "apps_uninstall",
            "arguments": {"kind": "apt", "target": "xfce4-session"},
        })["result"]
        self.assertTrue(blocked.get("isError"))

        # 非法探测地址必须拒绝
        bad_ep = self.rpc("tools/call", {
            "name": "instance_exit_ip",
            "arguments": {"instance_id": "default", "endpoints": ["http://169.254.169.254/latest/meta-data/"]},
        })["result"]
        self.assertTrue(bad_ep.get("isError"))

        managed = self.rpc("tools/call", {"name": "apps_managed", "arguments": {}})["result"]["structuredContent"]
        self.assertGreater(len(managed["recommended_apt"]), 0)
        jobs = self.rpc("tools/call", {"name": "jobs_list", "arguments": {}})["result"]["structuredContent"]
        self.assertEqual(jobs["jobs"], [])

    def test_keyring_secret_and_session_script_and_fifo_feed(self):
        self.assertIn("gnome-keyring", app_manager.BASE_DEPS_PACKAGES)
        self.assertIn("libglib2.0-bin", app_manager.BASE_DEPS_PACKAGES)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            old_data = os.environ.get("XFCE_PLUGIN_DATA_DIR")
            os.environ["XFCE_PLUGIN_DATA_DIR"] = str(tmp_p / "data")
            try:
                sec1 = srv_mod.ensure_keyring_secret("demo-inst")
                sec2 = srv_mod.ensure_keyring_secret("demo-inst")
                self.assertEqual(sec1, sec2)
                self.assertEqual(len(sec1), 32)
                key_file = srv_mod.keyring_secrets_root() / "demo-inst.key"
                self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)

                script_path = tmp_p / "session.sh"
                srv_mod.write_session_script(
                    script_path,
                    tmp_p / "run",
                    tmp_p / "home",
                    "1440x900",
                    "",
                    "netns_proxy",
                    is_isolated=True,
                )
                body = script_path.read_text(encoding="utf-8")
                self.assertIn('mkfifo -m 0600 "$XDG_RUNTIME_DIR/unlock"', body)
                self.assertIn("gnome-keyring-daemon --unlock --components=secrets", body)
                self.assertIn("keyring-ready", body)
                self.assertIn("keyring-skipped", body)
                self.assertNotIn(sec1, body, "session.sh 不得写入密钥环口令明文")

                # 实测 POSIX FIFO 投递与读取闭环
                fifo = tmp_p / "unlock"
                os.mkfifo(fifo, 0o600)
                received: list[str] = []

                import threading
                def _reader():
                    with fifo.open("r", encoding="utf-8") as fh:
                        received.append(fh.read().strip())

                rt = threading.Thread(target=_reader, daemon=True)
                rt.start()
                ok = srv_mod._feed_keyring_unlock_fifo(fifo, sec1, vnc_unit=None, timeout=5.0)
                rt.join(timeout=3.0)
                self.assertTrue(ok)
                self.assertEqual(received, [sec1])
            finally:
                if old_data is None:
                    os.environ.pop("XFCE_PLUGIN_DATA_DIR", None)
                else:
                    os.environ["XFCE_PLUGIN_DATA_DIR"] = old_data

class ReleasePackagingTests(unittest.TestCase):
    def test_deterministic_market_package(self):
        with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
            r1 = package_release.package_release(out_dir=Path(t1), skip_tests=True)
            r2 = package_release.package_release(out_dir=Path(t2), skip_tests=True)

            b1 = Path(r1["archive_path"]).read_bytes()
            b2 = Path(r2["archive_path"]).read_bytes()
            self.assertEqual(b1, b2, "两次打包产出的 .tar.gz 必须逐字节一致")
            self.assertEqual(r1["entry"]["sha256"], r2["entry"]["sha256"])
            self.assertEqual(r1["entry"]["content_digest"], r2["entry"]["content_digest"])

            sums = Path(r1["sha256sums_path"]).read_text(encoding="utf-8")
            self.assertEqual(sums, f"{r1['entry']['sha256']}  xfce-desktop-0.4.0.tar.gz\n")
            entry = json.loads(Path(r1["market_entry_path"]).read_text(encoding="utf-8"))
            self.assertEqual(entry["name"], "xfce-desktop")
            self.assertEqual(entry["version"], "0.4.0")
            self.assertEqual(entry["runtime"], "python3")
            self.assertEqual(entry["author"], {"name": "thedawn3"})
            self.assertIn("zh-CN", entry["i18n"])
            self.assertEqual(entry["source"]["license"], "MIT")
            self.assertTrue(entry["archive"].endswith("/releases/download/v0.4.0/xfce-desktop-0.4.0.tar.gz"))

    def test_github_workflows_present_and_clean(self):
        wf_dir = ROOT_DIR / ".github" / "workflows"
        for fname in ("ci.yml", "release.yml"):
            p = wf_dir / fname
            self.assertTrue(p.is_file(), f"缺少 GitHub Actions 工作流: {p}")
            content = p.read_text(encoding="utf-8")
            self.assertNotIn("/Users/", content)
            self.assertNotIn("rm -rf", content)
            self.assertIn("scripts/package_release.py", content)

class HighLevelToolsAndHostCLITests(unittest.TestCase):
    def test_v04_high_level_tools_name_resolution_and_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            env_patch = {
                "XFCE_PLUGIN_DATA_DIR": str(tmp_p / "data"),
                "XFCE_PLUGIN_RUNTIME_DIR": str(tmp_p / "run"),
                "XFCE_PLUGIN_CTRL_DIR": str(tmp_p / "ctrl"),
                "XFCE_DEFAULT_RESOLUTION": "1440x900",
                "XFCE_DEFAULT_PROXY": "",
            }
            running_ids: set[str] = set()

            def fake_inspect(instance_id, name, port, proxy_url, resolution, network_mode, timezone="", locale=""):
                is_run = instance_id in running_ids
                return {
                    "id": instance_id,
                    "name": name,
                    "is_default": instance_id == "default",
                    "running": is_run,
                    "degraded": False,
                    "vnc_active": is_run,
                    "web_active": is_run,
                    "egress_active": is_run and network_mode == "netns_proxy",
                    "relay_active": is_run and network_mode == "netns_proxy",
                    "netns_active": is_run and network_mode == "netns_proxy",
                    "keyring_ready": is_run,
                    "network_mode": network_mode,
                    "display": ":10" if is_run else "",
                    "port": port,
                    "proxy_url": netns_proxy.mask_proxy_url(proxy_url),
                    "proxy_configured": bool(proxy_url),
                    "resolution": resolution,
                    "timezone": timezone,
                    "locale": locale,
                    "url": f"http://127.0.0.1:{port}/viewer.html#password=mock" if is_run else "",
                    "home": str(srv_mod.instance_home_dir(instance_id)),
                }

            def fake_start(args):
                inst_id = srv_mod.resolve_target_instance(args.get("instance_id", "default"))
                running_ids.add(inst_id)
                return srv_mod._inspect_target_state(inst_id)

            def fake_stop(args):
                inst_id = srv_mod.resolve_target_instance(args.get("instance_id", "default"), allow_unregistered_id=True)
                running_ids.discard(inst_id)
                return {"id": inst_id, "stopped": True}

            def fake_launch(args):
                inst_id = srv_mod.resolve_target_instance(args.get("instance_id", "default"))
                return {"instance_id": inst_id, "desktop_id": args["desktop_id"], "name": "Firefox", "launched": True}

            fake_entries = {
                "firefox-esr.desktop": {"id": "firefox-esr.desktop", "name": "Firefox ESR", "comment": "Web Browser", "exec": "firefox-esr", "terminal": False},
                "xfce4-terminal.desktop": {"id": "xfce4-terminal.desktop", "name": "Terminal Emulator", "comment": "CLI", "exec": "xfce4-terminal", "terminal": False},
            }

            with mock.patch.dict(os.environ, env_patch), \
                 mock.patch.object(srv_mod, "inspect_desktop_state", side_effect=fake_inspect), \
                 mock.patch.object(srv_mod, "tool_desktop_start", side_effect=fake_start), \
                 mock.patch.object(srv_mod, "tool_desktop_stop", side_effect=fake_stop), \
                 mock.patch.object(srv_mod, "stop_units", side_effect=lambda iid: running_ids.discard(iid)), \
                 mock.patch.object(srv_mod, "collect_desktop_entries", return_value=fake_entries), \
                 mock.patch.object(srv_mod, "tool_apps_launch", side_effect=fake_launch), \
                 mock.patch.object(netns_proxy, "test_proxy_connectivity", return_value={"ok": True, "message": "ok", "proxy": "socks5h://u:***@127.0.0.1:1080", "latency_ms": 5}):

                # 1. desktop_up 按名称自动创建并启动（带代理默认 netns_proxy）
                up1 = srv_mod.tool_desktop_up({
                    "target": "东京浏览器",
                    "proxy_url": "socks5h://u:pw123@127.0.0.1:1080",
                    "timezone": "Asia/Tokyo",
                })
                self.assertEqual(up1["action"], "created_and_started")
                self.assertEqual(up1["instance"]["network_mode"], "netns_proxy")
                self.assertTrue(up1["instance"]["running"])
                self.assertNotIn("pw123", json.dumps(up1))

                # 2. 再次调用幂等（不重启）
                up2 = srv_mod.tool_desktop_up({"target": "东京浏览器"})
                self.assertEqual(up2["action"], "already_running")

                # 3. 变更时区自动更新并重启
                up3 = srv_mod.tool_desktop_up({"target": "东京浏览器", "timezone": "America/New_York"})
                self.assertEqual(up3["action"], "updated_and_restarted")
                self.assertEqual(up3["instance"]["timezone"], "America/New_York")

                # 4. desktop_app 模糊匹配应用名 + 桌面已停止时自动唤醒
                srv_mod.tool_desktop_down({"target": "东京浏览器"})
                self.assertNotIn(up1["instance"]["id"], running_ids)
                launched = srv_mod.tool_desktop_app({
                    "action": "launch",
                    "target": "东京浏览器",
                    "app": "firefox",
                    "auto_start": True,
                })
                self.assertTrue(launched["launched"])
                self.assertTrue(launched["auto_started"])
                self.assertEqual(launched["desktop_id"], "firefox-esr.desktop")

                # 5. desktop_apply dry_run 预览 + 正式对齐 + 脱敏回放幂等 + prune_extra
                cfg = {
                    "default": {"resolution": "1920x1080"},
                    "instances": [
                        {
                            "name": "东京浏览器",
                            "network_mode": "netns_proxy",
                            "proxy_url": "socks5h://u:***@127.0.0.1:1080",
                            "timezone": "America/New_York",
                            "running": True,
                        },
                        {
                            "name": "共享测试桌",
                            "network_mode": "shared",
                            "running": False,
                        },
                    ],
                }
                dry = srv_mod.tool_desktop_apply({"config": cfg, "dry_run": True})
                self.assertTrue(dry["dry_run"])
                self.assertEqual([s["op"] for s in dry["plan"]], ["update_default", "create"])

                applied = srv_mod.tool_desktop_apply({"config": cfg, "dry_run": False})
                self.assertEqual(applied["errors"], [])
                # 再次 apply 同一份脱敏配置应零变更
                idem = srv_mod.tool_desktop_apply({"config": cfg, "dry_run": True})
                self.assertEqual(idem["plan"], [])

                # 6. desktop_diagnose 体检
                diag = srv_mod.tool_desktop_diagnose({"target": "东京浏览器", "check_exit_ip": False, "include_logs": False})
                self.assertEqual(diag["instance_id"], up1["instance"]["id"])
                self.assertIn("issues", diag)
                self.assertIn("next_actions", diag)

                # 7. desktop_down 停止/删除/重复删除幂等
                del_res = srv_mod.tool_desktop_down({"target": "共享测试桌", "delete": True})
                self.assertTrue(del_res["deleted"])
                self.assertFalse(del_res["already_absent"])
                del_again = srv_mod.tool_desktop_down({"target": "共享测试桌", "delete": True})
                self.assertTrue(del_again["already_absent"])
                with self.assertRaises(ValueError):
                    srv_mod.tool_desktop_down({"target": "default", "delete": True})

    def test_host_cli_mcp_bridge_init_agents_and_skill_clean(self):
        # 1. Skill 与接入文档存在且零个人指纹
        for rel in ("skills/cage-xfce-desktop/SKILL.md", "docs/agent-integration.md", "scripts/cage_xfce_cli.py"):
            p = ROOT_DIR / rel
            self.assertTrue(p.is_file(), f"缺少文件: {p}")
            text = p.read_text(encoding="utf-8")
            self.assertNotIn("/Users/", text, f"发现本机绝对路径指纹: {rel}")
            self.assertNotIn("rm -rf", text, f"发现禁止递归删除命令: {rel}")

        # 2. 代理密码脱敏辅助
        self.assertEqual(
            cage_xfce_cli.redact_secrets("fail socks5h://alice:supersecret@127.0.0.1:1080 err"),
            "fail socks5h://alice:***@127.0.0.1:1080 err",
        )

        # 3. init-agents --json 与全局前置 --json 均输出完整三家 Agent 配置
        for cli_args in (["init-agents", "--json"], ["--json", "init-agents"]):
            out = subprocess.check_output(
                [sys.executable, "-B", str(SCRIPTS_DIR / "cage_xfce_cli.py"), *cli_args],
                text=True,
            )
            snippets = json.loads(out)
            self.assertIn("claude_code", snippets)
            self.assertIn("codex", snippets)
            self.assertIn("antigravity", snippets)

        # 4. 宿主机 MCP 桥接测试（通过 CAGE_XFCE_LOCAL_SERVER 指向本地 server.py）
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["CAGE_XFCE_LOCAL_SERVER"] = str(SERVER_PY)
            env["XFCE_PLUGIN_DATA_DIR"] = str(tmp_p / "data")
            env["XFCE_PLUGIN_RUNTIME_DIR"] = str(tmp_p / "run")
            env["XFCE_PLUGIN_CTRL_DIR"] = str(tmp_p / "ctrl")
            proc = subprocess.Popen(
                [sys.executable, "-B", str(SCRIPTS_DIR / "cage_xfce_cli.py"), "mcp"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                assert proc.stdin and proc.stdout
                def send(req_id, method, params=None):
                    msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
                    if params is not None:
                        msg["params"] = params
                    proc.stdin.write(json.dumps(msg) + "\n")
                    proc.stdin.flush()
                    return json.loads(proc.stdout.readline())

                init_r = send(1, "initialize", {"protocolVersion": "2024-11-05"})
                self.assertEqual(init_r["result"]["serverInfo"]["name"], "cage-xfce")
                self.assertEqual(init_r["result"]["serverInfo"]["version"], "0.4.0")

                tools_r = send(2, "tools/list")["result"]["tools"]
                self.assertEqual(len(tools_r), 8)
                self.assertEqual(
                    {t["name"] for t in tools_r},
                    {
                        "desktop_status", "desktop_up", "desktop_down",
                        "desktop_app", "desktop_apply", "desktop_diagnose",
                        "host_plugin_status", "host_plugin_configure",
                    },
                )

                host_st = send(3, "tools/call", {"name": "host_plugin_status", "arguments": {}})["result"]
                self.assertFalse(host_st.get("isError", False))
                self.assertTrue(host_st["structuredContent"]["guest_reachable"])

                guest_st = send(4, "tools/call", {"name": "desktop_status", "arguments": {}})["result"]
                self.assertFalse(guest_st.get("isError", False))
                self.assertEqual(guest_st["structuredContent"]["version"], "0.4.0")
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

if __name__ == "__main__":
    unittest.main(verbosity=2)
