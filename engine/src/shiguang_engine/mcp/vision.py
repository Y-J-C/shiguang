from base64 import b64encode
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from io import BytesIO
import ipaddress
import json
import re
from select import select
from socket import SHUT_RDWR
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from PIL import Image

from ..transport import ServiceUnavailable, direct_open
from ..storage.crypto import MediaCryptoError
from ..storage.media import Media

_SENSITIVE = re.compile(
    r"""(?ix)(?:https?://|data:|file:|(?:^|[\s("'`])[/\\]\S|[/\\][\w.~%-]+[/\\]|[a-z]:[/\\]|
    \b[\w.-]+\.(?:png|jpe?g|webp|sqlite3?|db)\b|
    (?:pass(?:word|wd)|secret|api[-_ ]?key|access[-_ ]?key|token|密码|密钥|令牌)\s*[:=：]|
    \b(?:bearer\s+\S+|sk-[\w-]+|AKIA[A-Z0-9]{16})\b|
    [A-Za-z0-9+/_-]{40,}={0,2})"""
)


class VisionFailure(ServiceUnavailable):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _host_kind(hostname):
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return "public"
    if address.is_unspecified or address.is_multicast or address.is_link_local:
        raise ValueError("Invalid vision endpoint")
    if address.is_loopback:
        return "loopback"
    if address.is_private or (address.version == 4 and address in _CGNAT):
        return "private"
    return "public"


@contextmanager
def _open_cancellable(request, check, attach, *, timeout=30):
    parsed = urlsplit(request.full_url)
    connection_type = HTTPSConnection if parsed.scheme == "https" else HTTPConnection
    connection = connection_type(parsed.hostname, parsed.port, timeout=timeout)
    detach = None
    try:
        check()
        connection.connect()
        transport = connection.sock

        def cancel():
            try:
                transport.shutdown(SHUT_RDWR)
            except OSError:
                pass
            transport.close()

        detach = attach(cancel)
        check()
        connection.request("POST", parsed.path, body=request.data, headers=dict(request.header_items()))
        deadline = monotonic() + timeout
        while True:
            check()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            if getattr(transport, "pending", lambda: 0)() or select([transport], [], [], min(0.2, remaining))[0]:
                break
        check()
        transport.settimeout(1)
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError("Invalid vision status")
            yield response
    finally:
        connection.close()
        if detach is not None:
            detach()


def _summary(payload, api_key):
    content = payload["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(part["text"] for part in content if part.get("type") == "text")
    if not isinstance(content, str):
        raise ValueError
    content = re.sub(r"^\s*<think>.*?</think>\s*", "", content, count=1, flags=re.DOTALL).strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL)
    summary = json.loads(fenced[1] if fenced else content)["summary"]
    if not isinstance(summary, str):
        raise ValueError
    summary = summary.strip()
    if not 1 <= len(summary) <= 600 or _SENSITIVE.search(summary) or (api_key and api_key in summary):
        raise ValueError
    if any(ord(char) < 32 and char not in "\n\t" for char in summary):
        raise ValueError
    return summary


class Vision:
    def __init__(self, endpoint, *, model="qwen3.8", timeout=30, max_tokens=256,
                 enable_thinking=None, api_key=None, remote_allowed=lambda: False, opener=direct_open):
        parsed = urlsplit(endpoint)
        kind = _host_kind(parsed.hostname) if parsed.hostname else "public"
        local = kind == "loopback"
        http_allowed = kind in ("loopback", "private")
        if (
            parsed.scheme not in (("http", "https") if http_allowed else ("https",))
            or not parsed.hostname or parsed.username is not None or parsed.port == 0
            or parsed.query or parsed.fragment or not parsed.path.endswith("/chat/completions")
            or any(char.isspace() or ord(char) < 33 for char in endpoint)
            or not isinstance(model, str) or not model or len(model) > 128
            or any(not 33 <= ord(char) <= 126 for char in model)
            or type(timeout) not in (int, float) or not 1 <= timeout <= 120
            or type(max_tokens) is not int or not 64 <= max_tokens <= 4096
            or (enable_thinking is not None and type(enable_thinking) is not bool)
        ):
            raise ValueError("Invalid vision endpoint")
        self.endpoint = endpoint
        self.model = model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.enable_thinking = enable_thinking
        self.local = local
        self.api_key = api_key
        self.remote_allowed = remote_allowed
        self.opener = opener

    def review(self, root, observation, check=lambda: None):
        def authorize():
            check()
            if not self.local and not self.remote_allowed():
                raise PermissionError("Remote visual review is disabled")

        authorize()
        try:
            api_key = self.api_key() if callable(self.api_key) else self.api_key
            if api_key is not None and (not api_key or any(not 33 <= ord(char) <= 126 for char in api_key)):
                raise ValueError
        except (OSError, ValueError, TypeError):
            raise VisionFailure("vision_unavailable", "Vision credential unavailable") from None
        try:
            if not observation.image:
                raise ValueError("Observation has no saved image")
            _mime, body = Media(root).original(observation.image)
            with Image.open(BytesIO(body)) as image:
                if image.size != (observation.width, observation.height):
                    raise ValueError
                image.thumbnail((1280, 1280))
                buffer = BytesIO()
                image.convert("RGB").save(buffer, "JPEG", quality=82)
            uri = "data:image/jpeg;base64," + b64encode(buffer.getvalue()).decode("ascii")
            payload = {"model": self.model, "stream": False, "max_tokens": self.max_tokens, "messages": [
                {"role": "user", "content": [
                    {"type": "text", "text": "用不超过200字简述可见活动。只返回 JSON 对象，字段 summary。严禁出现任何网址、文件路径、图片或数据库文件名、凭据或编码数据。"},
                    {"type": "image_url", "image_url": {"url": uri}},
                ]},
            ]}
            if self.enable_thinking is not None:
                payload["chat_template_kwargs"] = {"enable_thinking": self.enable_thinking}
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if api_key:
                headers["Authorization"] = "Bearer " + api_key
            request = Request(self.endpoint, json.dumps(payload).encode(), headers)
        except (OSError, ValueError, Image.DecompressionBombError, MediaCryptoError):
            raise VisionFailure("no_frames", "No readable screenshot for this record") from None
        authorize()
        try:
            attach = getattr(check, "attach", None)
            stream = (_open_cancellable(request, authorize, attach, timeout=self.timeout)
                      if attach and self.opener is direct_open
                      else self.opener(request, timeout=self.timeout))
            with stream as response:
                body = response.read(1_000_001)
                if len(body) > 1_000_000 or getattr(response, "length", None):
                    raise ValueError
            summary = _summary(json.loads(body), api_key)
        except HTTPError as error:
            error.close()
            raise VisionFailure("vision_unavailable", "Visual review unavailable") from None
        except TimeoutError:
            raise VisionFailure("timeout", "Visual review exceeded its deadline") from None
        except (OSError, HTTPException, ValueError, TypeError, IndexError, KeyError, AttributeError, RecursionError):
            raise VisionFailure("vision_unavailable", "Visual review unavailable") from None
        authorize()
        return summary
