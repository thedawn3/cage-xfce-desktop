#!/usr/bin/env python3
"""客机侧独立代理出口（egress）、netns 透明中继（relay）与出站出口 IP 探测模块。

设计目标（Fail-Closed，纯 Python 3 标准库，零外部二进制依赖）：
1. egress 进程运行在主网络命名空间，从 0600 配置文件加载上游代理（HTTP/HTTPS/SOCKS5/SOCKS5H，支持账密认证），
   以 umask 077 创建 0600 Unix Domain Socket，仅放行经严格域名/IP 校验的非回环出站 CONNECT 隧道。
2. relay 进程运行在独立 Linux netns（仅含 lo 与 dummy 黑洞口，禁 IPv6，iptables OUTPUT REDIRECT -> 15301）：
   - 127.0.0.1:53（UDP + TCP）：Fake-IP DNS（198.19.0.0/16），将域名映射为合成 IP，零本地 DNS 泄露；
   - 127.0.0.1:15301（TCP）：透明截获所有非回环出站 TCP，通过 SO_ORIGINAL_DST 还原目标并反查域名走 egress.sock；
   - 127.0.0.1:15302（TCP）：显式本地 SOCKS5 / HTTP 代理入口，同样统一转发至 egress.sock。
3. probe_exit_ip 支持直连、经上游代理或经运行中实例 egress.sock 探测真实出口 IP 与地域信息。
"""

import argparse
import asyncio
import base64
from collections import OrderedDict
import dataclasses
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import struct
import sys
import time
import urllib.parse
from pathlib import Path

ALLOWED_SCHEMES = ("http", "https", "socks5", "socks5h")
DEFAULT_PORTS = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}
SO_ORIGINAL_DST = 80
MAX_DNS_SIZE = 65535
DEFAULT_MAX_CONCURRENCY = 128
DNS_TCP_MAX_CONCURRENCY = 32
STREAM_IDLE_TIMEOUT = 600.0

# 严格 RFC 1035/1123 域名校验（拒绝控制字符、空白、头注入与超长标签）
HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)

# 禁止经 egress 出口穿透的本地/保留/未命中 Fake-IP 网段（防 SSRF）
BLOCKED_EGRESS_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("198.19.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fe80::/10"),
)

DEFAULT_GEOIP_ENDPOINTS = (
    ("ipwho.is", "https://ipwho.is/"),
    ("ipinfo.io", "https://ipinfo.io/json"),
    ("api.ip.sb", "https://api.ip.sb/geoip"),
    ("api.ipify.org", "https://api.ipify.org?format=json"),
)

@dataclasses.dataclass(frozen=True)
class ProxyConfig:
    scheme: str
    host: str
    port: int
    username: str = ""
    password: str = ""

def validate_target_host(host: str, *, block_local_ip: bool = False) -> str:
    """严格校验目标主机名或 IP，彻底阻断 CRLF / HTTP CONNECT 头注入与 SSRF 原始回环 IP。"""
    text = (host or "").strip()
    if not text or len(text) > 253 or any(ord(ch) < 33 or ord(ch) > 126 for ch in text):
        raise ValueError("目标主机名包含非法字符或长度超限")
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        ip_obj = ipaddress.ip_address(text)
        if block_local_ip:
            for net in BLOCKED_EGRESS_NETS:
                if ip_obj in net:
                    raise ValueError(f"拒绝连接受保护本地/保留地址: {ip_obj}")
        return str(ip_obj)
    except ValueError as ip_err:
        if "拒绝连接受保护" in str(ip_err):
            raise
    norm = text.rstrip(".").lower()
    if not norm or len(norm) > 253 or not HOSTNAME_RE.match(norm):
        raise ValueError("目标域名格式不合法")
    if block_local_ip and norm in ("localhost", "localhost.localdomain"):
        raise ValueError("拒绝连接 localhost 目标")
    return norm

def parse_proxy_url(raw: str) -> ProxyConfig:
    """严格校验并解析上游代理地址（拒绝多余 path/query/fragment 与控制字符）。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("代理地址不能为空")
    if len(text) > 512 or any(ch in text for ch in ("\n", "\r", "\x00", " ", "\t")):
        raise ValueError("代理地址包含非法空白或控制字符")
    parsed = urllib.parse.urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise ValueError("代理地址仅支持 http://、https://、socks5:// 或 socks5h://")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.params:
        raise ValueError("代理地址不能包含路径、查询参数或片段")
    host = parsed.hostname or ""
    if not host:
        raise ValueError("代理地址缺少主机名")
    validate_target_host(host, block_local_ip=False)
    try:
        port = parsed.port if parsed.port is not None else DEFAULT_PORTS[scheme]
    except ValueError as exc:
        raise ValueError("代理地址端口无效") from exc
    if not (1 <= port <= 65535):
        raise ValueError("代理地址端口必须在 1~65535 之间")
    username = urllib.parse.unquote(parsed.username) if parsed.username else ""
    password = urllib.parse.unquote(parsed.password) if parsed.password else ""
    if len(username.encode("utf-8")) > 255 or len(password.encode("utf-8")) > 255:
        raise ValueError("代理认证用户名或密码长度不能超过 255 字节")
    return ProxyConfig(scheme=scheme, host=host, port=port, username=username, password=password)

def mask_proxy_url(raw: str) -> str:
    """对外展示与日志输出时隐藏代理密码，避免凭据明文泄露。"""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        cfg = parse_proxy_url(text)
    except ValueError:
        return "<invalid-proxy>"
    host_disp = f"[{cfg.host}]" if ":" in cfg.host else cfg.host
    if cfg.username or cfg.password:
        user_disp = urllib.parse.quote(cfg.username, safe="") if cfg.username else ""
        auth = f"{user_disp}:***@" if cfg.password else f"{user_disp}@"
    else:
        auth = ""
    return f"{cfg.scheme}://{auth}{host_disp}:{cfg.port}"

def _recv_exact_sync(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("上游代理提前关闭连接")
        buf.extend(chunk)
    return bytes(buf)

def test_proxy_connectivity(raw: str, timeout: float = 8.0) -> dict:
    """同步检测上游代理 TCP 连通性与 SOCKS5 握手/认证状态（不返回密码明文）。"""
    cfg = parse_proxy_url(raw)
    masked = mask_proxy_url(raw)
    started = time.monotonic()
    sock = None
    try:
        sock = socket.create_connection((cfg.host, cfg.port), timeout=timeout)
        sock.settimeout(timeout)
        if cfg.scheme == "https":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=cfg.host)
        if cfg.scheme in ("socks5", "socks5h"):
            methods = b"\x00\x02" if (cfg.username or cfg.password) else b"\x00"
            sock.sendall(bytes([5, len(methods)]) + methods)
            ver, method = _recv_exact_sync(sock, 2)
            if ver != 5:
                raise ConnectionError(f"非标准 SOCKS5 协议版本: {ver}")
            if method == 0xFF:
                raise ConnectionError("上游 SOCKS5 代理拒绝了当前认证方式")
            if method == 0x02:
                u_bytes = cfg.username.encode("utf-8")
                p_bytes = cfg.password.encode("utf-8")
                sock.sendall(bytes([1, len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
                auth_ver, status = _recv_exact_sync(sock, 2)
                if auth_ver != 1 or status != 0:
                    raise ConnectionError("SOCKS5 用户名或密码认证失败")
            elif method != 0x00:
                raise ConnectionError(f"不支持的 SOCKS5 认证方式: {method}")
            msg = "SOCKS5 代理连通且握手/认证成功"
        else:
            msg = f"{cfg.scheme.upper()} 代理端口连通正常"
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": True,
            "proxy": masked,
            "scheme": cfg.scheme,
            "host": cfg.host,
            "port": cfg.port,
            "latency_ms": latency_ms,
            "message": msg,
        }
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "proxy": masked,
            "scheme": cfg.scheme,
            "host": cfg.host,
            "port": cfg.port,
            "latency_ms": latency_ms,
            "message": str(exc),
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

class FakeIPTable:
    """将隔离命名空间内查询的域名映射为 198.19.0.1 ~ 198.19.254.254 的合成 IP。"""

    def __init__(self, max_entries: int = 16384):
        self._max_entries = max_entries
        self._domain_to_ip: OrderedDict[str, str] = OrderedDict()
        self._ip_to_domain: dict[str, str] = {}
        self._cursor = 1

    def allocate(self, domain: str) -> str:
        norm = validate_target_host(domain, block_local_ip=False)
        if norm in self._domain_to_ip:
            ip = self._domain_to_ip[norm]
            self._domain_to_ip.move_to_end(norm)
            return ip

        if len(self._domain_to_ip) >= self._max_entries:
            _, old_ip = self._domain_to_ip.popitem(last=False)
            self._ip_to_domain.pop(old_ip, None)

        for _ in range(65024):
            val = self._cursor
            self._cursor = (self._cursor % 65024) + 1
            hi = (val >> 8) & 0xFF
            lo = val & 0xFF
            if lo == 0 or lo == 255:
                continue
            candidate = f"198.19.{hi}.{lo}"
            if candidate not in self._ip_to_domain:
                self._domain_to_ip[norm] = candidate
                self._ip_to_domain[candidate] = norm
                return candidate
        raise RuntimeError("Fake-IP 地址池耗尽")

    def lookup(self, ip: str) -> str | None:
        domain = self._ip_to_domain.get(ip)
        if domain and domain in self._domain_to_ip:
            self._domain_to_ip.move_to_end(domain)
        return domain

def parse_dns_question(packet: bytes) -> tuple[int, int, str, int, int, int] | None:
    """解析 RFC 1035 DNS 请求首个问题记录，严格拒绝非法字符、压缩指针和超长报文。"""
    if len(packet) < 12:
        return None
    txid, flags, qdcount, _, _, _ = struct.unpack("!HHHHHH", packet[:12])
    if qdcount < 1:
        return None
    offset = 12
    labels: list[str] = []
    seen = 0
    while offset < len(packet):
        length = packet[offset]
        if length == 0:
            offset += 1
            break
        if length & 0xC0 or length > 63:
            return None
        offset += 1
        if offset + length > len(packet):
            return None
        raw_label = packet[offset : offset + length]
        try:
            label = raw_label.decode("ascii")
        except UnicodeDecodeError:
            return None
        if any(ord(ch) < 33 or ord(ch) > 126 for ch in label):
            return None
        labels.append(label)
        offset += length
        seen += 1
        if seen > 128:
            return None
    if offset + 4 > len(packet):
        return None
    qtype, qclass = struct.unpack("!HH", packet[offset : offset + 4])
    qend = offset + 4
    qname = ".".join(labels).lower()
    if qname:
        try:
            qname = validate_target_host(qname, block_local_ip=False)
        except ValueError:
            return None
    return txid, flags, qname, qtype, qclass, qend

def build_dns_response(query: bytes, table: FakeIPTable) -> bytes | None:
    """构造本地 Fake-IP DNS 应答报文：A 返回合成 IP，AAAA 及其他返回 NOERROR 空答复。"""
    parsed = parse_dns_question(query)
    if parsed is None:
        return None
    txid, req_flags, qname, qtype, qclass, qend = parsed
    opcode = (req_flags >> 11) & 0x0F
    rd = (req_flags >> 8) & 0x01
    resp_flags = (1 << 15) | (opcode << 11) | (rd << 8) | (1 << 7)
    question = query[12:qend]

    answer = b""
    ancount = 0
    if qclass == 1 and qtype == 1 and qname:
        if qname in ("localhost", "localhost.localdomain"):
            ip_str = "127.0.0.1"
        else:
            ip_str = table.allocate(qname)
        answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + socket.inet_aton(ip_str)
        ancount = 1

    header = struct.pack("!HHHHHH", txid, resp_flags, 1, ancount, 0, 0)
    return header + question + answer

async def _copy_stream(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(src.read(65536), timeout=STREAM_IDLE_TIMEOUT)
            if not chunk:
                break
            dst.write(chunk)
            await asyncio.wait_for(dst.drain(), timeout=30.0)
        if dst.can_write_eof():
            dst.write_eof()
    except (OSError, asyncio.TimeoutError, asyncio.CancelledError):
        pass

async def _pipe_bidirectional(
    a_reader: asyncio.StreamReader,
    a_writer: asyncio.StreamWriter,
    b_reader: asyncio.StreamReader,
    b_writer: asyncio.StreamWriter,
) -> None:
    t1 = asyncio.create_task(_copy_stream(a_reader, b_writer))
    t2 = asyncio.create_task(_copy_stream(b_reader, a_writer))
    try:
        await asyncio.gather(t1, t2)
    finally:
        for task in (t1, t2):
            if not task.done():
                task.cancel()
        await asyncio.gather(t1, t2, return_exceptions=True)

def _format_host_port(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"

def _split_host_port(target: str, *, block_local_ip: bool = False) -> tuple[str, int]:
    text = (target or "").strip()
    if any(ch in text for ch in ("\r", "\n", " ", "\t", "\x00")):
        raise ValueError("目标地址包含非法空白或控制字符")
    if text.startswith("["):
        end = text.find("]")
        if end < 0 or end + 2 > len(text) or text[end + 1] != ":":
            raise ValueError("无效的 IPv6 目标地址")
        host = text[1:end]
        port = int(text[end + 2 :])
    else:
        host, sep, port_str = text.rpartition(":")
        if not sep or not host:
            raise ValueError("无效的目标地址")
        port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError("目标端口无效")
    clean_host = validate_target_host(host, block_local_ip=block_local_ip)
    return clean_host, port

async def _dial_via_http_proxy(
    cfg: ProxyConfig, dest_host: str, dest_port: int, timeout: float = 20.0
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    clean_host = validate_target_host(dest_host, block_local_ip=False)
    ssl_ctx = ssl.create_default_context() if cfg.scheme == "https" else None
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(cfg.host, cfg.port, ssl=ssl_ctx),
        timeout=timeout,
    )
    try:
        dest = _format_host_port(clean_host, dest_port)
        lines = [f"CONNECT {dest} HTTP/1.1", f"Host: {dest}", "Proxy-Connection: keep-alive"]
        if cfg.username or cfg.password:
            token = base64.b64encode(f"{cfg.username}:{cfg.password}".encode("utf-8")).decode("ascii")
            lines.append(f"Proxy-Authorization: Basic {token}")
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        writer.write(payload)
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
        status_line = header.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        parts = status_line.split(" ", 2)
        if len(parts) < 2 or parts[1] != "200":
            raise ConnectionError(f"上游 HTTP 代理拒绝 CONNECT: {status_line}")
        return reader, writer
    except BaseException:
        writer.close()
        raise

async def _dial_via_socks5_proxy(
    cfg: ProxyConfig, dest_host: str, dest_port: int, timeout: float = 20.0
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    clean_host = validate_target_host(dest_host, block_local_ip=False)
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(cfg.host, cfg.port),
        timeout=timeout,
    )
    try:
        has_auth = bool(cfg.username or cfg.password)
        methods = b"\x00\x02" if has_auth else b"\x00"
        writer.write(bytes([5, len(methods)]) + methods)
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        ver, method = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        if ver != 5:
            raise ConnectionError(f"SOCKS5 协议版本异常: {ver}")
        if method == 0x02:
            if not has_auth:
                raise ConnectionError("上游 SOCKS5 代理需要用户名密码认证")
            u_b = cfg.username.encode("utf-8")
            p_b = cfg.password.encode("utf-8")
            writer.write(bytes([1, len(u_b)]) + u_b + bytes([len(p_b)]) + p_b)
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            aver, status = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
            if aver != 1 or status != 0:
                raise ConnectionError("SOCKS5 认证失败")
        elif method != 0x00:
            raise ConnectionError(f"SOCKS5 认证协商失败: method={method}")

        addr_payload = b""
        try:
            ip_obj = ipaddress.ip_address(clean_host)
            if isinstance(ip_obj, ipaddress.IPv4Address):
                addr_payload = b"\x01" + ip_obj.packed
            else:
                addr_payload = b"\x04" + ip_obj.packed
        except ValueError:
            host_b = clean_host.encode("idna")
            if len(host_b) > 255:
                raise ValueError("目标域名过长")
            addr_payload = b"\x03" + bytes([len(host_b)]) + host_b

        writer.write(b"\x05\x01\x00" + addr_payload + struct.pack("!H", dest_port))
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        rver, rep, _, atyp = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
        if rver != 5 or rep != 0:
            raise ConnectionError(f"SOCKS5 连接目标失败: rep={rep}")
        if atyp == 1:
            await asyncio.wait_for(reader.readexactly(4 + 2), timeout=timeout)
        elif atyp == 3:
            alen = (await asyncio.wait_for(reader.readexactly(1), timeout=timeout))[0]
            await asyncio.wait_for(reader.readexactly(alen + 2), timeout=timeout)
        elif atyp == 4:
            await asyncio.wait_for(reader.readexactly(16 + 2), timeout=timeout)
        else:
            raise ConnectionError(f"SOCKS5 返回未知地址类型: {atyp}")
        return reader, writer
    except BaseException:
        writer.close()
        raise

async def dial_upstream_proxy(
    cfg: ProxyConfig, dest_host: str, dest_port: int, timeout: float = 20.0
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if cfg.scheme in ("socks5", "socks5h"):
        return await _dial_via_socks5_proxy(cfg, dest_host, dest_port, timeout=timeout)
    return await _dial_via_http_proxy(cfg, dest_host, dest_port, timeout=timeout)

async def run_egress_server(
    socket_path: str,
    proxy_url: str,
    ready_file: str = "",
    stop_event: asyncio.Event | None = None,
) -> None:
    """运行外侧出口守护进程：umask 077 建 0600 Unix Socket，严格校验目标并转发至上游代理。"""
    cfg = parse_proxy_url(proxy_url)
    sock_file = Path(socket_path)
    sock_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sock_file.exists() or sock_file.is_symlink():
        sock_file.unlink()

    slots = asyncio.Semaphore(DEFAULT_MAX_CONCURRENCY)
    active_tasks: set[asyncio.Task] = set()

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            active_tasks.add(task)
        remote_writer = None
        upgraded = False
        try:
            async with slots:
                raw_header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
                if len(raw_header) > 8192:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    await writer.drain()
                    return
                first_line = raw_header.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
                parts = first_line.split(" ")
                if len(parts) != 3 or parts[0].upper() != "CONNECT":
                    writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    await writer.drain()
                    return
                try:
                    dest_host, dest_port = _split_host_port(parts[1], block_local_ip=True)
                except ValueError:
                    writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                    await writer.drain()
                    return
                remote_reader, remote_writer = await dial_upstream_proxy(cfg, dest_host, dest_port)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await asyncio.wait_for(writer.drain(), timeout=15.0)
                upgraded = True
                await _pipe_bidirectional(reader, writer, remote_reader, remote_writer)
        except Exception as exc:
            # 仅在尚未升级为透传流时回复 502，避免向已建立的 TLS/二进制流注入垃圾字节
            if not upgraded:
                try:
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                    await asyncio.wait_for(writer.drain(), timeout=5.0)
                except (OSError, asyncio.TimeoutError):
                    pass
            sys.stderr.write(f"[netns-egress] tunnel error: {exc}\n")
            sys.stderr.flush()
        finally:
            if task is not None:
                active_tasks.discard(task)
            if remote_writer is not None:
                remote_writer.close()
            writer.close()

    old_umask = os.umask(0o077)
    try:
        server = await asyncio.start_unix_server(handle_client, path=str(sock_file))
    finally:
        os.umask(old_umask)
    os.chmod(sock_file, 0o600)

    if ready_file:
        Path(ready_file).write_text("ready\n", encoding="utf-8")
    sys.stderr.write(f"[netns-egress] listening on {sock_file} -> {mask_proxy_url(proxy_url)}\n")
    sys.stderr.flush()

    ev = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    if stop_event is None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, ev.set)
            except NotImplementedError:
                pass

    try:
        await ev.wait()
    finally:
        # Python 3.13 起 wait_closed() 会等待所有活跃连接结束，退出时必须先主动中断长连接避免卡死
        server.close()
        if hasattr(server, "abort_clients"):
            server.abort_clients()
        for t in list(active_tasks):
            if not t.done():
                t.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=2.0)
        except asyncio.TimeoutError:
            pass

    if sock_file.exists():
        try:
            sock_file.unlink()
        except OSError:
            pass

async def _open_egress_tunnel(
    egress_sock: str, dest_host: str, dest_port: int, timeout: float = 20.0
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    clean_host = validate_target_host(dest_host, block_local_ip=True)
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(egress_sock), timeout=timeout)
    try:
        dest = _format_host_port(clean_host, dest_port)
        writer.write(f"CONNECT {dest} HTTP/1.1\r\nHost: {dest}\r\n\r\n".encode("ascii"))
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
        if not header.startswith(b"HTTP/1.1 200 "):
            status_line = header.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
            raise ConnectionError(f"egress 出口连接失败: {status_line}")
        return reader, writer
    except BaseException:
        writer.close()
        raise

async def run_relay_server(
    egress_sock: str,
    dns_port: int = 53,
    redir_port: int = 15301,
    proxy_port: int = 15302,
    ready_file: str = "",
    stop_event: asyncio.Event | None = None,
) -> None:
    """运行 netns 内透明中继：Fake-IP DNS + SO_ORIGINAL_DST TCP + 显式本地代理。"""
    table = FakeIPTable()
    slots = asyncio.Semaphore(DEFAULT_MAX_CONCURRENCY)
    dns_tcp_slots = asyncio.Semaphore(DNS_TCP_MAX_CONCURRENCY)
    active_tasks: set[asyncio.Task] = set()

    class FakeDNSUDP(asyncio.DatagramProtocol):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self.transport = transport

        def datagram_received(self, data: bytes, addr: tuple) -> None:
            if len(data) > MAX_DNS_SIZE:
                return
            reply = build_dns_response(data, table)
            if reply is not None:
                self.transport.sendto(reply, addr)

    async def handle_dns_tcp(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            active_tasks.add(task)
        try:
            async with dns_tcp_slots:
                length = int.from_bytes(await asyncio.wait_for(reader.readexactly(2), 5.0), "big")
                if length <= 0 or length > MAX_DNS_SIZE:
                    return
                query = await asyncio.wait_for(reader.readexactly(length), 5.0)
                reply = build_dns_response(query, table)
                if reply is not None:
                    writer.write(struct.pack("!H", len(reply)) + reply)
                    await asyncio.wait_for(writer.drain(), 5.0)
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        finally:
            if task is not None:
                active_tasks.discard(task)
            writer.close()

    async def handle_transparent_tcp(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            active_tasks.add(task)
        remote_writer = None
        try:
            async with slots:
                raw_sock = writer.get_extra_info("socket")
                orig = raw_sock.getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)
                dst_port = int.from_bytes(orig[2:4], "big")
                dst_ip = socket.inet_ntoa(orig[4:8])
                if dst_port == 0 or dst_ip.startswith("127."):
                    return
                dest_host = table.lookup(dst_ip) or dst_ip
                remote_reader, remote_writer = await _open_egress_tunnel(egress_sock, dest_host, dst_port)
                await _pipe_bidirectional(reader, writer, remote_reader, remote_writer)
        except Exception:
            pass
        finally:
            if task is not None:
                active_tasks.discard(task)
            if remote_writer is not None:
                remote_writer.close()
            writer.close()

    async def handle_explicit_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            active_tasks.add(task)
        remote_writer = None
        try:
            async with slots:
                first = await asyncio.wait_for(reader.readexactly(1), timeout=10.0)
                if first == b"\x05":
                    nmethods = (await asyncio.wait_for(reader.readexactly(1), 5.0))[0]
                    await asyncio.wait_for(reader.readexactly(nmethods), 5.0)
                    writer.write(b"\x05\x00")
                    await asyncio.wait_for(writer.drain(), 5.0)
                    ver, cmd, _, atyp = await asyncio.wait_for(reader.readexactly(4), 5.0)
                    if ver != 5 or cmd != 1:
                        return
                    if atyp == 1:
                        dest_host = socket.inet_ntoa(await asyncio.wait_for(reader.readexactly(4), 5.0))
                    elif atyp == 3:
                        hlen = (await asyncio.wait_for(reader.readexactly(1), 5.0))[0]
                        dest_host = (await asyncio.wait_for(reader.readexactly(hlen), 5.0)).decode("ascii", "strict")
                    elif atyp == 4:
                        dest_host = socket.inet_ntop(socket.AF_INET6, await asyncio.wait_for(reader.readexactly(16), 5.0))
                    else:
                        return
                    dest_port = int.from_bytes(await asyncio.wait_for(reader.readexactly(2), 5.0), "big")
                    if dest_port == 0:
                        return
                    dest_host = table.lookup(dest_host) or dest_host
                    remote_reader, remote_writer = await _open_egress_tunnel(egress_sock, dest_host, dest_port)
                    writer.write(b"\x05\x00\x00\x01" + bytes(6))
                    await asyncio.wait_for(writer.drain(), 5.0)
                    await _pipe_bidirectional(reader, writer, remote_reader, remote_writer)
                else:
                    rest_header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
                    raw_header = first + rest_header
                    if len(raw_header) > 16384:
                        return
                    lines = raw_header.split(b"\r\n")
                    req_parts = lines[0].decode("ascii", errors="replace").split(" ")
                    if len(req_parts) != 3:
                        return
                    method, target, proto = req_parts[0].upper(), req_parts[1], req_parts[2]
                    if method == "CONNECT":
                        dest_host, dest_port = _split_host_port(target, block_local_ip=False)
                        dest_host = table.lookup(dest_host) or dest_host
                        remote_reader, remote_writer = await _open_egress_tunnel(egress_sock, dest_host, dest_port)
                        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        await asyncio.wait_for(writer.drain(), 5.0)
                        await _pipe_bidirectional(reader, writer, remote_reader, remote_writer)
                    else:
                        parsed = urllib.parse.urlparse(target)
                        dest_host = parsed.hostname or ""
                        dest_port = parsed.port or (443 if parsed.scheme == "https" else 80)
                        if not dest_host:
                            return
                        dest_host = table.lookup(dest_host) or dest_host
                        remote_reader, remote_writer = await _open_egress_tunnel(egress_sock, dest_host, dest_port)
                        path = parsed.path or "/"
                        if parsed.query:
                            path += "?" + parsed.query
                        rewritten = [f"{method} {path} {proto}".encode("ascii")]
                        for hdr in lines[1:]:
                            if hdr.lower().startswith(b"proxy-connection:") or hdr.lower().startswith(b"proxy-authorization:"):
                                continue
                            rewritten.append(hdr)
                        remote_writer.write(b"\r\n".join(rewritten))
                        await asyncio.wait_for(remote_writer.drain(), 10.0)
                        await _pipe_bidirectional(reader, writer, remote_reader, remote_writer)
        except Exception:
            pass
        finally:
            if task is not None:
                active_tasks.discard(task)
            if remote_writer is not None:
                remote_writer.close()
            writer.close()

    loop = asyncio.get_running_loop()
    udp_transport, _ = await loop.create_datagram_endpoint(FakeDNSUDP, local_addr=("127.0.0.1", dns_port))
    servers = [
        await asyncio.start_server(handle_dns_tcp, "127.0.0.1", dns_port),
        await asyncio.start_server(handle_transparent_tcp, "127.0.0.1", redir_port),
        await asyncio.start_server(handle_explicit_proxy, "127.0.0.1", proxy_port),
    ]
    if ready_file:
        Path(ready_file).write_text("ready\n", encoding="utf-8")
    sys.stderr.write(
        f"[netns-relay] ready dns=127.0.0.1:{dns_port} redir=127.0.0.1:{redir_port} proxy=127.0.0.1:{proxy_port}\n"
    )
    sys.stderr.flush()

    ev = stop_event or asyncio.Event()
    if stop_event is None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, ev.set)
            except NotImplementedError:
                pass

    try:
        await ev.wait()
    finally:
        udp_transport.close()
        for srv in servers:
            srv.close()
            if hasattr(srv, "abort_clients"):
                srv.abort_clients()
        for t in list(active_tasks):
            if not t.done():
                t.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(
                asyncio.gather(*(srv.wait_closed() for srv in servers), return_exceptions=True),
                timeout=2.0,
            )
        except asyncio.TimeoutError:
            pass

def _decode_chunked_body(raw: bytes) -> bytes:
    out = bytearray()
    pos = 0
    total = len(raw)
    while pos < total:
        line_end = raw.find(b"\r\n", pos)
        if line_end < 0:
            break
        size_token = raw[pos:line_end].split(b";", 1)[0].strip()
        if not size_token:
            break
        chunk_size = int(size_token, 16)
        pos = line_end + 2
        if chunk_size == 0:
            break
        out.extend(raw[pos : pos + chunk_size])
        pos += chunk_size + 2
    return bytes(out)

async def _upgrade_writer_tls(
    writer: asyncio.StreamWriter, ssl_ctx: ssl.SSLContext, server_hostname: str, timeout: float
) -> None:
    """兼容 Python 3.10 与 3.11+ 的 asyncio StreamWriter TLS 升级。"""
    if hasattr(writer, "start_tls"):
        await asyncio.wait_for(writer.start_tls(ssl_ctx, server_hostname=server_hostname), timeout=timeout)
        return
    loop = asyncio.get_running_loop()
    new_transport = await asyncio.wait_for(
        loop.start_tls(writer.transport, writer._protocol, ssl_ctx, server_hostname=server_hostname),
        timeout=timeout,
    )
    writer._transport = new_transport

def _parse_geoip_payload(source: str, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("GeoIP 响应非 JSON 对象")
    if payload.get("success") is False:
        raise ValueError(str(payload.get("message") or "GeoIP 查询返回失败"))
    ip_str = str(payload.get("ip") or payload.get("query") or "").strip()
    if not ip_str:
        raise ValueError("GeoIP 响应缺少 ip 字段")
    ipaddress.ip_address(ip_str)

    country = str(payload.get("country") or "").strip()
    country_code = str(payload.get("country_code") or payload.get("countryCode") or "").strip().upper()
    if not country_code and len(country) == 2 and country.isalpha():
        country_code = country.upper()
    region = str(payload.get("region") or payload.get("regionName") or "").strip()
    city = str(payload.get("city") or "").strip()
    conn = payload.get("connection") if isinstance(payload.get("connection"), dict) else {}
    org = str(
        payload.get("org")
        or payload.get("organization")
        or payload.get("isp")
        or conn.get("isp")
        or conn.get("org")
        or ""
    ).strip()

    loc_parts: list[str] = []
    for part in (city, region, country):
        if part and part not in loc_parts:
            loc_parts.append(part)
    location = ", ".join(loc_parts)
    if country_code and country_code not in location:
        location = f"{location} ({country_code})" if location else country_code

    return {
        "ip": ip_str,
        "country": country,
        "country_code": country_code,
        "region": region,
        "city": city,
        "org": org,
        "location": location or "未知地域",
        "source": source,
    }

async def _http_get_json_via_route(
    url: str,
    *,
    proxy_cfg: ProxyConfig | None = None,
    egress_sock: str = "",
    timeout: float = 10.0,
) -> dict:
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("探测地址仅支持 http/https")
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    validate_target_host(host, block_local_ip=bool(egress_sock))

    writer = None
    try:
        if egress_sock:
            reader, writer = await _open_egress_tunnel(egress_sock, host, port, timeout=timeout)
            if scheme == "https":
                await _upgrade_writer_tls(writer, ssl.create_default_context(), host, timeout=timeout)
        elif proxy_cfg is not None:
            reader, writer = await dial_upstream_proxy(proxy_cfg, host, port, timeout=timeout)
            if scheme == "https":
                await _upgrade_writer_tls(writer, ssl.create_default_context(), host, timeout=timeout)
        else:
            ssl_ctx = ssl.create_default_context() if scheme == "https" else None
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=ssl_ctx, server_hostname=host if ssl_ctx else None),
                timeout=timeout,
            )

        host_hdr = _format_host_port(host, port) if (scheme == "http" and port != 80) or (scheme == "https" and port != 443) else host
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            "User-Agent: xfce-desktop/0.3\r\n"
            "Accept: application/json\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(req)
        await asyncio.wait_for(writer.drain(), timeout=timeout)

        raw_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
        header_lines = raw_headers.decode("iso-8859-1", errors="replace").split("\r\n")
        status_parts = header_lines[0].split(" ", 2)
        if len(status_parts) < 2 or status_parts[1] != "200":
            raise ConnectionError(f"探测接口返回非 200 状态: {header_lines[0]}")

        headers_map: dict[str, str] = {}
        for line in header_lines[1:]:
            if ":" in line:
                k, _, v = line.partition(":")
                headers_map[k.strip().lower()] = v.strip()

        raw_body = await asyncio.wait_for(reader.read(65536), timeout=timeout)
        if "chunked" in headers_map.get("transfer-encoding", "").lower():
            raw_body = _decode_chunked_body(raw_body)
        return json.loads(raw_body.decode("utf-8"))
    finally:
        if writer is not None:
            writer.close()

async def _probe_exit_ip_async(
    proxy_url: str = "",
    *,
    egress_sock: str = "",
    timeout: float = 10.0,
    endpoints: list[tuple[str, str]] | tuple[tuple[str, str], ...] | None = None,
) -> dict:
    proxy_cfg = parse_proxy_url(proxy_url) if proxy_url else None
    masked = mask_proxy_url(proxy_url) if proxy_url else ""
    via = "netns_egress" if egress_sock else ("proxy_url" if proxy_cfg else "direct")
    targets = list(endpoints) if endpoints else list(DEFAULT_GEOIP_ENDPOINTS)
    started = time.monotonic()
    errors: list[str] = []

    for source_name, url in targets:
        try:
            payload = await _http_get_json_via_route(
                url,
                proxy_cfg=proxy_cfg,
                egress_sock=egress_sock,
                timeout=timeout,
            )
            geo = _parse_geoip_payload(source_name, payload)
            latency_ms = int((time.monotonic() - started) * 1000)
            return {
                "ok": True,
                **geo,
                "latency_ms": latency_ms,
                "proxy": masked,
                "via": via,
                "message": f"出口检测成功：{geo['ip']}（{geo['location']}）",
            }
        except Exception as exc:
            errors.append(f"{source_name}: {exc}")

    latency_ms = int((time.monotonic() - started) * 1000)
    return {
        "ok": False,
        "ip": "",
        "country": "",
        "country_code": "",
        "region": "",
        "city": "",
        "org": "",
        "location": "",
        "source": "",
        "latency_ms": latency_ms,
        "proxy": masked,
        "via": via,
        "message": "全部出口探测源均失败：" + "; ".join(errors[:3]),
    }

def probe_exit_ip(
    proxy_url: str = "",
    *,
    egress_sock: str = "",
    timeout: float = 10.0,
    endpoints: list[tuple[str, str]] | tuple[tuple[str, str], ...] | None = None,
) -> dict:
    """同步检测真实出站出口 IP 与地域（支持直连、上游代理或运行中实例 egress.sock）。"""
    return asyncio.run(
        _probe_exit_ip_async(
            proxy_url=proxy_url,
            egress_sock=egress_sock,
            timeout=timeout,
            endpoints=endpoints,
        )
    )

def main() -> None:
    parser = argparse.ArgumentParser(description="XFCE 插件 netns 独立代理进程")
    sub = parser.add_subparsers(dest="role", required=True)

    p_egress = sub.add_parser("egress", help="主网络命名空间出口代理进程")
    p_egress.add_argument("--config", required=True, help="0600 JSON 配置文件路径")

    p_relay = sub.add_parser("relay", help="隔离 netns 内透明中继与 Fake-IP DNS")
    p_relay.add_argument("--egress-sock", required=True, help="egress Unix Socket 路径")
    p_relay.add_argument("--dns-port", type=int, default=53)
    p_relay.add_argument("--redir-port", type=int, default=15301)
    p_relay.add_argument("--proxy-port", type=int, default=15302)
    p_relay.add_argument("--ready-file", default="")

    args = parser.parse_args()
    if args.role == "egress":
        cfg_data = json.loads(Path(args.config).read_text(encoding="utf-8"))
        asyncio.run(
            run_egress_server(
                cfg_data["socket_path"],
                cfg_data["proxy_url"],
                ready_file=cfg_data.get("ready_file", ""),
            )
        )
    elif args.role == "relay":
        asyncio.run(
            run_relay_server(
                args.egress_sock,
                dns_port=args.dns_port,
                redir_port=args.redir_port,
                proxy_port=args.proxy_port,
                ready_file=args.ready_file,
            )
        )

if __name__ == "__main__":
    main()
