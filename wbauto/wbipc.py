"""wbipc 客户端：通过 WorkBuddy 桌面端本机 RPC 代发 HTTP 请求。

零凭据设计：脚本不读取、不解密、不持有任何账号令牌，鉴权由运行中的客户端
自己附加。客户端没运行时本通道不可用（会明确报错，而不是静默失败）。

协议（逆向自客户端自身实现）：
  · 传输：POSIX 为 unix socket，Windows 为命名管道 \\\\.\\pipe\\wbipc-<id>
  · 帧：换行分隔的 UTF-8 JSON，无长度前缀
  · 握手：session_hello → session_challenge → session_prove → session_hello_ack
          proof = HMAC-SHA256(ticket, 长度前缀拼接(标签, 协议版本, endpoint,
                 client_nonce, server_nonce)) → base64url（无填充）
          ticket_id = sha256(ticket) 的前 16 位小写 hex
  · 调用：{"id", "method", "params", "mode"}，回复 {"jsonrpc","id","result"|"error"}
  · 发现文件：~/.workbuddy/wbipc/endpoint.json（可用 WORKBUDDY_CONFIG_DIR 覆盖）

实现注意：读帧必须用 recv 增量缓冲按 \\n 切分。用 buffered read(n) 会阻塞
到凑满 n 字节，表现为「服务端 handshake timed out」而非连接失败，极难排查。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import struct
import sys

PROTOCOL = 1
PIPE_REQUEST = "wb.request"
MAX_FRAME = 8 * 1024 * 1024
DEFAULT_TIMEOUT = 20.0


class WbipcError(RuntimeError):
    """wbipc 通道错误。code 与服务端错误码对齐，便于上层分类处理。"""

    def __init__(self, code: str, message: str):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message


def config_dir() -> str:
    return (os.environ.get("WORKBUDDY_CONFIG_DIR") or "").strip() or os.path.join(
        os.path.expanduser("~"), ".workbuddy"
    )


def discovery_path(cfg_dir: str | None = None) -> str:
    return os.path.join(cfg_dir or config_dir(), "wbipc", "endpoint.json")


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def ticket_id(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()[:16]


def compute_proof(ticket: str, side: str, endpoint: str,
                  client_nonce: str, server_nonce: str) -> str:
    """HMAC-SHA256(ticket, 长度前缀拼接的转录字段) → base64url。

    side 取 "client" / "server"，对应标签 wbipc-c / wbipc-s。
    """
    label = "wbipc-c" if side == "client" else "wbipc-s"
    parts = [label, str(PROTOCOL), endpoint, client_nonce, server_nonce]
    buf = b""
    for part in parts:
        raw = part.encode("utf-8")
        buf += struct.pack(">I", len(raw)) + raw
    return _b64u(hmac.new(ticket.encode("utf-8"), buf, hashlib.sha256).digest())


class WbipcClient:
    """单连接 wbipc 客户端。用作上下文管理器。"""

    def __init__(self, endpoint: str, ticket: str, timeout: float = DEFAULT_TIMEOUT,
                 client_id: str = "wbauto", client_version: str = "1.0.0"):
        self.endpoint = endpoint
        self.ticket = ticket
        self.timeout = timeout
        self.client_id = client_id
        self.client_version = client_version
        self.epoch = ""
        self._sock = None
        self._buf = b""
        self._next_id = 0

    # -- 传输层 ---------------------------------------------------------
    def _connect(self):
        if self._sock is not None:
            return self._sock
        if sys.platform == "win32":
            raise WbipcError("E_UNSUPPORTED", "Windows 命名管道通道尚未实现")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.endpoint)
        except OSError as exc:
            sock.close()
            raise WbipcError(
                "E_CONNECT",
                "无法连接客户端 wbipc（%s）。请确认 WorkBuddy 桌面端正在运行" % exc,
            ) from exc
        self._sock = sock
        return sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._buf = b""

    def __enter__(self) -> "WbipcClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _send(self, obj: dict) -> None:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self._connect().sendall(data)

    def _recv(self) -> dict:
        """按 \\n 切分读取一帧，增量缓冲，跨 chunk 拼接。"""
        sock = self._connect()
        while b"\n" not in self._buf:
            try:
                chunk = sock.recv(65536)
            except socket.timeout as exc:
                raise WbipcError("E_TIMEOUT", "等待客户端响应超时") from exc
            if not chunk:
                raise WbipcError("E_EOF", "连接被客户端关闭")
            self._buf += chunk
            if len(self._buf) > MAX_FRAME:
                raise WbipcError("E_FRAME_TOO_LARGE", "单帧超过 %d 字节" % MAX_FRAME)
        line, _, rest = self._buf.partition(b"\n")
        self._buf = rest
        if not line.strip():
            return self._recv()
        try:
            return json.loads(line.decode("utf-8"))
        except ValueError as exc:
            raise WbipcError("E_BAD_FRAME", "帧不是合法 JSON：%s" % exc) from exc

    # -- 握手 -----------------------------------------------------------
    def handshake(self) -> dict:
        client_nonce = _b64u(os.urandom(16))
        self._send({
            "type": "session_hello",
            "protocol_min": PROTOCOL,
            "protocol_max": PROTOCOL,
            "client_nonce": client_nonce,
            "ticket_id": ticket_id(self.ticket),
            "client": {"kind": "cli", "id": self.client_id,
                       "version": self.client_version},
        })
        frame = self._recv()
        if frame.get("type") == "session_hello_error":
            raise WbipcError("E_HELLO_REJECTED",
                             "握手被拒绝：%s（endpoint.json 可能已过期）"
                             % frame.get("code"))
        if frame.get("type") != "session_challenge":
            raise WbipcError("E_PROTOCOL",
                             "期望 session_challenge，收到 %r" % frame.get("type"))
        server_nonce = frame.get("server_nonce") or ""
        expected = compute_proof(self.ticket, "server", self.endpoint,
                                 client_nonce, server_nonce)
        if not hmac.compare_digest(frame.get("server_proof") or "", expected):
            raise WbipcError("E_SERVER_PROOF", "服务端证明校验失败，ticket 不匹配")
        self._send({
            "type": "session_prove",
            "client_proof": compute_proof(self.ticket, "client", self.endpoint,
                                          client_nonce, server_nonce),
        })
        ack = self._recv()
        if ack.get("type") != "session_hello_ack":
            raise WbipcError("E_PROTOCOL", "握手未确认：%r" % ack.get("type"))
        self.epoch = ack.get("connection_epoch", "")
        return ack

    # -- RPC ------------------------------------------------------------
    def call(self, method: str, params: dict | None = None,
             mode: str | None = None) -> dict:
        self._next_id += 1
        rid = self._next_id
        frame = {"id": rid, "method": method, "params": params or {}}
        if mode:
            frame["mode"] = mode
        self._send(frame)
        while True:
            reply = self._recv()
            if reply.get("id") != rid:  # 跳过心跳等无关帧
                continue
            if "error" in reply:
                err = reply.get("error") or {}
                raise WbipcError(str(err.get("code", "E_INTERNAL")),
                                 str(err.get("message", "")))
            return reply.get("result") or {}

    def get_pipe(self, name: str = PIPE_REQUEST) -> str:
        return self.call("broker/GetPipe", {"pipe": name}).get("channel", "")

    def http(self, method: str, path: str, body: dict | None = None,
             query: dict | None = None, channel: str | None = None) -> tuple:
        """经客户端代发 HTTP。返回 (status, 文本)。

        鉴权由客户端附加，本方法不接受也不传递 Authorization。
        """
        ch = channel or self.get_pipe()
        if not ch:
            raise WbipcError("E_NO_PIPE", "客户端未提供 %s 通道" % PIPE_REQUEST)
        params: dict = {"method": method, "path": path}
        if query:
            params["query"] = {k: str(v) for k, v in query.items()}
        if body is not None:
            params["headers"] = {"content-type": "application/json"}
            params["body_b64"] = base64.b64encode(
                json.dumps(body, ensure_ascii=False).encode("utf-8")
            ).decode()
        res = self.call("%s/http.fetch" % ch, params, mode="call")
        text = base64.b64decode(res.get("body_b64", "")).decode("utf-8", "replace")
        return int(res.get("status") or 0), text


def load_endpoint(path: str | None = None) -> tuple:
    """读取 endpoint.json，返回 (endpoint, ticket)。"""
    p = path or discovery_path()
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    endpoint = data.get("endpoint") or ""
    ticket = data.get("ticket") or ""
    if not endpoint or not ticket:
        raise WbipcError("E_DISCOVERY", "endpoint.json 缺少 endpoint / ticket")
    return endpoint, ticket


def open_client(path: str | None = None, timeout: float = DEFAULT_TIMEOUT,
                client_version: str = "1.0.0") -> WbipcClient:
    """打开并完成握手的客户端；失败抛 WbipcError。"""
    endpoint, ticket = load_endpoint(path)
    client = WbipcClient(endpoint, ticket, timeout=timeout,
                         client_version=client_version)
    try:
        client.handshake()
    except Exception:
        client.close()
        raise
    return client
