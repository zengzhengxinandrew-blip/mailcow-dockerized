"""Bounded import of template bodies from files and public web pages."""

import email
import email.policy
import html
import http.client
import io
import ipaddress
import re
import socket
import ssl
import time
import zipfile
from urllib.parse import urljoin, urlparse


MAX_IMPORT_BYTES = 5 * 1024 * 1024


def _decode(data, charset=None):
    for encoding in (charset, "utf-8-sig", "gb18030"):
        if not encoding:
            continue
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeError):
            pass
    raise ValueError("无法识别文件编码，请保存为 UTF-8 后重试")


def _plain_html(text):
    return "<p>" + html.escape(text).replace("\r\n", "\n").replace("\n", "<br>\n") + "</p>"


def parse_file(filename, data):
    if not data or len(data) > MAX_IMPORT_BYTES:
        raise ValueError("导入文件不能为空或超过 5 MB")
    suffix = str(filename or "").lower().rsplit(".", 1)[-1]
    if suffix == "zip":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                choices = [item for item in archive.infolist() if not item.is_dir() and
                           item.filename.lower().endswith((".html", ".htm", ".txt", ".eml")) and
                           item.file_size <= MAX_IMPORT_BYTES]
                if not choices:
                    raise ValueError("压缩包里没有不超过 5 MB 的 HTML、TXT 或 EML 文件")
                item = sorted(choices, key=lambda value: value.filename)[0]
                with archive.open(item) as stream:
                    content = stream.read(MAX_IMPORT_BYTES + 1)
                if len(content) > MAX_IMPORT_BYTES:
                    raise ValueError("压缩包内容超过 5 MB")
                return parse_file(item.filename, content)
        except (zipfile.BadZipFile, RuntimeError) as exc:
            raise ValueError("无法读取 ZIP 压缩包") from exc
    if suffix == "rar":
        raise ValueError("RAR 导入请先转换为 ZIP；附件上传仍支持 RAR")
    if suffix in ("htm", "html"):
        text = _decode(data)
        match = re.search(r"<body\b[^>]*>(.*?)</body\s*>", text, re.I | re.S)
        return {"html": (match.group(1) if match else text).strip(), "subject": ""}
    if suffix == "txt":
        return {"html": _plain_html(_decode(data)), "subject": ""}
    if suffix == "eml":
        message = email.message_from_bytes(data, policy=email.policy.default)
        part = message.get_body(preferencelist=("html", "plain"))
        if part is None:
            raise ValueError("EML 中未找到可导入的正文")
        content = part.get_content()
        return {"html": content if part.get_content_type() == "text/html" else _plain_html(content),
                "subject": str(message.get("Subject", ""))[:998]}
    raise ValueError("仅支持 TXT、HTML、EML 和 ZIP 正文导入")


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, address, port, **kwargs):
        super().__init__(host, port, **kwargs)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, address, port, **kwargs):
        super().__init__(host, port, **kwargs)
        self.address = address

    def connect(self):
        sock = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def fetch_url(url):
    for _ in range(4):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("请输入公开的 HTTP 或 HTTPS 网页地址")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if port not in (80, 443):
            raise ValueError("网页导入只接受标准端口")
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
            raise ValueError("网页地址不能指向内网或保留地址")
        address = addresses[0][4][0]
        cls = _PinnedHTTPS if parsed.scheme == "https" else _PinnedHTTP
        connection = cls(parsed.hostname, address, port, timeout=8,
                         context=ssl.create_default_context()) if parsed.scheme == "https" else cls(
                             parsed.hostname, address, port, timeout=8)
        try:
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            connection.request("GET", target, headers={"Host": parsed.netloc,
                                "User-Agent": "Wismail-Template-Importer/1.0", "Accept": "text/html"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise ValueError("网页重定向地址缺失")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError("网页读取失败，HTTP {}".format(response.status))
            if "text/html" not in (response.getheader("Content-Type") or "").lower():
                raise ValueError("该地址返回的不是 HTML 网页")
            deadline = time.monotonic() + 15
            chunks, size = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("网页读取超时")
                connection.sock.settimeout(min(remaining, 8))
                block = response.read(min(65536, MAX_IMPORT_BYTES + 1 - size))
                if not block:
                    break
                chunks.append(block)
                size += len(block)
                if size > MAX_IMPORT_BYTES:
                    raise ValueError("网页内容超过 5 MB")
            data = b"".join(chunks)
            charset = response.headers.get_content_charset()
            return parse_file("page.html", _decode(data, charset).encode("utf-8"))
        except http.client.HTTPException as exc:
            raise ValueError("网页响应格式无效") from exc
        finally:
            connection.close()
    raise ValueError("网页重定向次数过多")
