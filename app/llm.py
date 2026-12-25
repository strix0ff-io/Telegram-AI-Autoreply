import asyncio
import ipaddress
import json
import socket
from urllib.parse import urlsplit

import httpx

from app.config import Config
from app.reply import contains_internal_record, strip_model_reasoning
from app.schemas import OwnerSettings


class LLMError(Exception):
    def __init__(self, code: str, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def origin(url: str) -> str:
    u = urlsplit(url)
    port = u.port or (443 if u.scheme == "https" else 80)
    return f"{u.scheme}://{u.hostname}:{port}"


def validate_endpoint(url: str, config: Config):
    # Exact origins are deployment authority, not writable through Telegram/API.
    try:
        allowed = origin(url) in {
            origin(x.strip()) for x in config.llm_allowed_origins.split(",") if x.strip()
        }
    except ValueError as e:
        raise LLMError("invalid_endpoint") from e
    if not allowed:
        raise LLMError("endpoint_not_allowlisted")
    u = urlsplit(url)
    if u.scheme not in {"http", "https"} or u.username or u.password or u.query or u.fragment:
        raise LLMError("invalid_endpoint")
    if u.path.rstrip("/") != "/v1":
        raise LLMError("invalid_endpoint_path")


async def pinned_url(url: str) -> tuple[str, str]:
    """Resolve once, validate, connect to that address (also prevents DNS rebinding)."""
    u = urlsplit(url)
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        records = await asyncio.get_running_loop().getaddrinfo(
            u.hostname,
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as e:
        raise LLMError("dns_unavailable", True) from e
    addresses = [ipaddress.ip_address(r[4][0]) for r in records]
    if not addresses:
        raise LLMError("dns_unavailable", True)
    for address in addresses:
        # Private and loopback addresses are required for LOCAL inference, but never metadata endpoints.
        if (
            address.is_link_local
            or address.is_multicast
            or address.is_unspecified
            # Python also classifies the legitimate IPv6 loopback ::1 as reserved.
            or (address.is_reserved and not address.is_loopback)
        ):
            raise LLMError("unsafe_endpoint_address")
        if str(address) in {"100.100.100.200", "168.63.129.16"} or getattr(address, "ipv4_mapped", None):
            raise LLMError("unsafe_endpoint_address")
    selected = str(addresses[0])
    authority = f"[{selected}]" if ":" in selected else selected
    return f"{u.scheme}://{authority}:{port}{u.path}", u.netloc


class Provider:
    def __init__(
        self,
        config: Config,
        settings: OwnerSettings,
        key: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.config, self.settings, self.key, self.transport = config, settings, key, transport

    async def request(self, path: str, body: dict | None = None):
        validate_endpoint(self.settings.base_url, self.config)
        try:
            # DNS resolution consumes the same deadline as connection and response reading.
            async with asyncio.timeout(self.settings.timeout):
                target, host = await pinned_url(self.settings.base_url.rstrip("/") + path)
                # Reject compressed responses before httpx can allocate their expanded body.
                headers = {"Host": host, "Accept-Encoding": "identity"}
                if self.key:
                    headers["Authorization"] = f"Bearer {self.key}"
                async with httpx.AsyncClient(
                    timeout=self.settings.timeout,
                    follow_redirects=False,
                    trust_env=False,
                    transport=self.transport,
                ) as client:
                    async with client.stream(
                        "POST" if body is not None else "GET",
                        target,
                        headers=headers,
                        json=body,
                        extensions={"sni_hostname": urlsplit(self.settings.base_url).hostname},
                    ) as r:
                        if r.headers.get("content-encoding", "identity").strip().lower() != "identity":
                            raise LLMError("provider_unsupported_encoding")
                        if r.status_code >= 400:
                            # Inspect bounded error text only for known failure classes; never expose/log it.
                            error_body = bytearray()
                            async for chunk in r.aiter_bytes(chunk_size=65536):
                                error_body.extend(chunk[: 65536 - len(error_body)])
                                if len(error_body) >= 65536:
                                    break
                            error_text = error_body.decode("utf-8", errors="replace").lower()
                            if r.status_code == 400 and any(
                                marker in error_text
                                for marker in (
                                    "model has crashed",
                                    "model reloaded",
                                    "channel error",
                                    "model unloaded",
                                )
                            ):
                                raise LLMError("provider_model_crashed", True)
                            raise LLMError(
                                f"provider_http_{r.status_code}", r.status_code in {429, 502, 503, 504}
                            )
                        if r.status_code != 200:
                            raise LLMError("provider_redirect_or_protocol")
                        data = bytearray()
                        async for chunk in r.aiter_bytes(chunk_size=65536):
                            if len(data) + len(chunk) > 2_000_000:
                                raise LLMError("provider_response_too_large")
                            data.extend(chunk)
                        return json.loads(data)
        except (httpx.TimeoutException, TimeoutError) as e:
            raise LLMError("provider_timeout", True) from e
        except httpx.HTTPError as e:
            raise LLMError("provider_unavailable", True) from e
        except (ValueError, UnicodeError, RecursionError) as e:
            raise LLMError("provider_invalid_json") from e

    async def models(self) -> list[str]:
        data = await self.request("/models")
        try:
            models = data["data"]
            if not isinstance(models, list):
                raise ValueError("invalid_models")
            result = []
            for item in models[:100]:
                model = item["id"]
                if not isinstance(model, str) or not model.strip() or len(model) > 200 or "\0" in model:
                    raise ValueError("invalid_model_id")
                model.encode("utf-8")
                result.append(model)
            return result
        except (KeyError, TypeError, ValueError, UnicodeError) as e:
            raise LLMError("provider_invalid_models") from e

    async def generate(self, messages: list[dict]) -> str:
        if not self.settings.model:
            raise LLMError("model_not_selected")
        body = {
            "model": self.settings.model,
            "messages": messages,
            "stream": False,
            "max_tokens": self.settings.max_output_tokens,
        }
        for name in ("temperature", "top_p"):
            if (value := getattr(self.settings, name)) is not None:
                body[name] = value
        data = await self.request("/chat/completions", body)
        try:
            choice = data["choices"][0]
            message = choice["message"]
            text = message["content"]
            if message.get("tool_calls") or choice.get("finish_reason") not in {"stop", "length"}:
                raise LLMError("provider_unsupported_completion")
            if not isinstance(text, str) or not text.strip() or len(text) > 16000:
                raise LLMError("provider_empty_or_oversize_completion")
            if "\0" in text:
                raise LLMError("provider_invalid_completion")
            text.encode("utf-8")
            text = strip_model_reasoning(text)
            if not text:
                raise LLMError("provider_empty_or_oversize_completion")
            if contains_internal_record(text):
                raise LLMError("provider_internal_record")
            return text.strip()
        except (KeyError, IndexError, TypeError, UnicodeError) as e:
            raise LLMError("provider_invalid_completion") from e
