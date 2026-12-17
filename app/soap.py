"""Protocol layer: build SOAP 1.1/1.2 envelopes, send them, parse the replies."""

import base64
import hashlib
import logging
import os
import time
import xml.etree.ElementTree as ET  # used only to BUILD XML
from collections import OrderedDict
from datetime import datetime, timezone

import httpx
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring  # safe parsing of backend XML
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from .context import REQUEST_ID_VAR

_log = logging.getLogger(__name__)

# SOAP envelope namespaces
SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
SOAP12_ENV = "http://www.w3.org/2003/05/soap-envelope"

# WS-Security namespaces
WSSE_NS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU_NS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
_PW_TEXT = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordText"
_PW_DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"

ET.register_namespace("soapenv", SOAP_ENV)
ET.register_namespace("soap12", SOAP12_ENV)
ET.register_namespace("wsse", WSSE_NS)
ET.register_namespace("wsu", WSU_NS)


class SoapError(Exception):
    """Base class for backend failures."""


class SoapFault(SoapError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class SoapTransportError(SoapError):
    """Backend unreachable, or it returned something that is not valid SOAP."""


class SoapTimeout(SoapError):
    pass


class SoapCircuitOpenError(SoapError):
    """Raised when the circuit breaker is open — fast-fails without touching the backend."""


def _add_wss_header(
    envelope: ET.Element, env_ns: str, username: str, password: str, pw_type: str
) -> None:
    """Attach a WS-Security UsernameToken header to the envelope."""
    header = ET.SubElement(envelope, f"{{{env_ns}}}Header")
    security = ET.SubElement(header, f"{{{WSSE_NS}}}Security")
    token = ET.SubElement(security, f"{{{WSSE_NS}}}UsernameToken")
    ET.SubElement(token, f"{{{WSSE_NS}}}Username").text = username

    if pw_type == "digest":
        nonce_bytes = os.urandom(16)
        created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # WS-Security PasswordDigest: Base64(SHA-1(nonce + created + password))
        digest = base64.b64encode(
            hashlib.sha1(nonce_bytes + created.encode() + password.encode()).digest()
        ).decode()
        pw_el = ET.SubElement(token, f"{{{WSSE_NS}}}Password")
        pw_el.set("Type", _PW_DIGEST)
        pw_el.text = digest
        ET.SubElement(token, f"{{{WSSE_NS}}}Nonce").text = base64.b64encode(nonce_bytes).decode()
        ET.SubElement(token, f"{{{WSU_NS}}}Created").text = created
    else:
        pw_el = ET.SubElement(token, f"{{{WSSE_NS}}}Password")
        pw_el.set("Type", _PW_TEXT)
        pw_el.text = password


def build_envelope(
    operation: str,
    namespace: str,
    params: dict,
    soap_version: str = "1.1",
    ws_username: str = "",
    ws_password: str = "",
    ws_password_type: str = "digest",
) -> bytes:
    env_ns = SOAP_ENV if soap_version == "1.1" else SOAP12_ENV
    envelope = ET.Element(f"{{{env_ns}}}Envelope")
    if ws_username:
        _add_wss_header(envelope, env_ns, ws_username, ws_password, ws_password_type)
    body = ET.SubElement(envelope, f"{{{env_ns}}}Body")
    op = ET.SubElement(body, f"{{{namespace}}}{operation}")
    for key, value in params.items():
        # Assigning .text escapes <, > and &, so input cannot inject markup.
        ET.SubElement(op, f"{{{namespace}}}{key}").text = str(value)
    return ET.tostring(envelope, encoding="utf-8", xml_declaration=True)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_body(content: bytes, operation: str):
    """Parse the SOAP envelope and return the <{operation}Response> element."""
    try:
        root = fromstring(content, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException, ValueError) as exc:
        raise SoapTransportError("Backend returned invalid XML") from exc

    # Accept both SOAP 1.1 and 1.2 envelopes.
    body = root.find(f"{{{SOAP_ENV}}}Body")
    if body is None:
        body = root.find(f"{{{SOAP12_ENV}}}Body")
    if body is None or len(body) == 0:
        raise SoapTransportError("Backend reply has no SOAP Body")

    env_ns = SOAP12_ENV if SOAP12_ENV in body.tag else SOAP_ENV
    first = body[0]

    if first.tag == f"{{{env_ns}}}Fault":
        if env_ns == SOAP_ENV:
            # SOAP 1.1: flat <faultcode> and <faultstring> children
            fields = {_local(c.tag): (c.text or "") for c in first}
            raise SoapFault(
                fields.get("faultcode", "Server"), fields.get("faultstring", "Unknown fault")
            )
        else:
            # SOAP 1.2: <Code><Value> and <Reason><Text>
            code_el = first.find(f"{{{env_ns}}}Code/{{{env_ns}}}Value")
            reason_el = first.find(f"{{{env_ns}}}Reason/{{{env_ns}}}Text")
            code = (
                (code_el.text or "Receiver").rsplit(":", 1)[-1]
                if code_el is not None
                else "Receiver"
            )
            msg = (reason_el.text or "Unknown fault") if reason_el is not None else "Unknown fault"
            raise SoapFault(code, msg)

    if _local(first.tag) != f"{operation}Response":
        raise SoapTransportError(f"Unexpected reply element: {_local(first.tag)}")
    return first


def parse_response(content: bytes, operation: str) -> dict:
    """Return the fields of <{operation}Response> as a flat dict."""
    return {_local(c.tag): (c.text or "") for c in _parse_body(content, operation)}


def parse_list_response(content: bytes, operation: str, item_tag: str) -> list[dict]:
    """Return a list of flat dicts, one per <item_tag> child of <{operation}Response>."""
    return [
        {_local(c.tag): (c.text or "") for c in item}
        for item in _parse_body(content, operation)
        if _local(item.tag) == item_tag
    ]


def parse_paged_response(content: bytes, operation: str, item_tag: str) -> tuple[list[dict], dict]:
    """Return (items, meta) where meta holds scalar siblings of the repeated item elements."""
    items, meta = [], {}
    for child in _parse_body(content, operation):
        local = _local(child.tag)
        if local == item_tag:
            items.append({_local(c.tag): (c.text or "") for c in child})
        else:
            meta[local] = child.text or ""
    return items, meta


# Operations whose names start with these prefixes are treated as reads and may be cached.
_READ_PREFIXES = ("Get", "List", "Find", "Search", "Ping")
# Operations whose names start with these prefixes mutate state and flush the cache.
_WRITE_PREFIXES = ("Create", "Update", "Delete", "Put", "Patch")


class _CacheEntry:
    __slots__ = ("value", "expires_at")

    def __init__(self, value: object, ttl: float) -> None:
        self.value = value
        self.expires_at = time.monotonic() + ttl


class SoapClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        url: str,
        namespace: str,
        soap_version: str = "1.1",
        ws_username: str = "",
        ws_password: str = "",
        ws_password_type: str = "digest",
        max_attempts: int = 1,
        cache_ttl: float = 0,
        cache_max_size: int = 1000,
        cb_failure_threshold: int = 5,
        cb_recovery_timeout: float = 60,
    ):
        self.http = http
        self.url = url
        self.namespace = namespace
        self.soap_version = soap_version
        self.ws_username = ws_username
        self.ws_password = ws_password
        self.ws_password_type = ws_password_type
        self._cache_ttl = cache_ttl
        self._cache_max_size = max(1, cache_max_size)
        self._cache: OrderedDict[tuple, _CacheEntry] = OrderedDict()
        # Circuit breaker state (0 threshold = disabled)
        self._cb_threshold = cb_failure_threshold
        self._cb_recovery = cb_recovery_timeout
        self._cb_failures = 0
        self._cb_state = "closed"  # "closed" | "open" | "half_open"
        self._cb_opened_at = 0.0
        # Build the retry decorator at construction time so max_attempts is captured.
        # Only SoapTransportError is retried — Faults are deterministic backend rejections
        # and Timeouts are unlikely to clear on retry within the same deadline.
        self._post = retry(
            retry=retry_if_exception_type(SoapTransportError),
            stop=stop_after_attempt(max(1, max_attempts)),
            wait=wait_exponential(multiplier=0.1, min=0.1, max=2),
            before_sleep=lambda rs: _log.warning(
                "SOAP transport error (attempt %d), retrying: %s",
                rs.attempt_number,
                rs.outcome.exception(),
            ),
            reraise=True,
        )(self._post_once)

    def _cache_key(self, operation: str, params: dict) -> tuple:
        return (operation, tuple(sorted(params.items())))

    def _cache_get(self, key: tuple) -> object | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        if time.monotonic() >= entry.expires_at:
            del self._cache[key]  # lazy eviction on access
            return None
        return entry.value

    def _cache_set(self, key: tuple, value: object) -> None:
        if key in self._cache:
            self._cache.move_to_end(key)  # pragma: no cover — only under true concurrency
        elif len(self._cache) >= self._cache_max_size:
            self._evict_expired_or_oldest()
        self._cache[key] = _CacheEntry(value, self._cache_ttl)

    def _evict_expired_or_oldest(self) -> None:
        now = time.monotonic()
        expired = [k for k, e in self._cache.items() if e.expires_at <= now]
        for k in expired:
            del self._cache[k]
        if len(self._cache) >= self._cache_max_size:
            self._cache.popitem(last=False)  # still full — drop oldest

    def cache_clear(self) -> None:
        self._cache.clear()

    # --- Circuit breaker ---

    def _cb_check(self) -> None:
        """Raise SoapCircuitOpenError if the circuit is open and recovery has not elapsed."""
        if self._cb_threshold <= 0 or self._cb_state == "closed":
            return
        if self._cb_state == "open":
            elapsed = time.monotonic() - self._cb_opened_at
            if elapsed >= self._cb_recovery:
                self._cb_state = "half_open"
                _log.info("Circuit half-open: allowing one probe request")
                return
            remaining = self._cb_recovery - elapsed
            raise SoapCircuitOpenError(
                f"Circuit open after {self._cb_failures} failures ({remaining:.0f}s until probe)"
            )
        # half_open — let this request through as the probe

    def _cb_on_success(self) -> None:
        if self._cb_state != "closed":
            _log.info("Circuit closed after successful probe (was %s)", self._cb_state)
        self._cb_failures = 0
        self._cb_state = "closed"

    def _cb_on_failure(self) -> None:
        if self._cb_state == "half_open":
            self._cb_state = "open"
            self._cb_opened_at = time.monotonic()
            _log.warning("Circuit re-opened after failed half-open probe")
            return
        self._cb_failures += 1
        if self._cb_threshold > 0 and self._cb_failures >= self._cb_threshold:
            if self._cb_state == "closed":
                self._cb_state = "open"
                self._cb_opened_at = time.monotonic()
                _log.warning(
                    "Circuit opened after %d consecutive transport errors", self._cb_failures
                )

    @property
    def circuit_state(self) -> str:
        """Current state: closed | open | half_open. Passively ages open → half_open."""
        if self._cb_threshold > 0 and self._cb_state == "open":
            if time.monotonic() - self._cb_opened_at >= self._cb_recovery:
                self._cb_state = "half_open"
        return self._cb_state

    async def _call_with_cb(self, operation: str, params: dict) -> bytes:
        """Dispatch through the circuit breaker then the retry wrapper."""
        self._cb_check()
        try:
            # Retry reads only: resending a write could apply it twice.
            send = self._post if self._is_read(operation) else self._post_once
            result = await send(operation, params)
            self._cb_on_success()
            return result
        except (SoapTransportError, SoapTimeout):
            self._cb_on_failure()
            raise

    async def _post_once(self, operation: str, params: dict) -> bytes:
        payload = build_envelope(
            operation,
            self.namespace,
            params,
            soap_version=self.soap_version,
            ws_username=self.ws_username,
            ws_password=self.ws_password,
            ws_password_type=self.ws_password_type,
        )
        if self.soap_version == "1.2":
            # SOAP 1.2 embeds the action in the Content-Type; there is no SOAPAction header.
            headers = {
                "Content-Type": (
                    f'application/soap+xml; charset=utf-8; action="{self.namespace}/{operation}"'
                )
            }
        else:
            headers = {
                "Content-Type": "text/xml; charset=utf-8",
                "SOAPAction": f'"{self.namespace}/{operation}"',
            }
        # Forward the current request ID so the backend can correlate its own logs.
        rid = REQUEST_ID_VAR.get()
        if rid != "-":
            headers["X-Request-ID"] = rid
        try:
            response = await self.http.post(self.url, content=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise SoapTimeout("Backend timed out") from exc
        except httpx.HTTPError as exc:
            raise SoapTransportError("Could not reach backend") from exc

        # Both SOAP versions send Faults with HTTP 500; those bodies must still be parsed.
        if response.status_code not in (200, 500):
            raise SoapTransportError(f"Backend returned HTTP {response.status_code}")
        return response.content

    def _is_read(self, operation: str) -> bool:
        return operation.startswith(_READ_PREFIXES)

    def _is_write(self, operation: str) -> bool:
        return operation.startswith(_WRITE_PREFIXES)

    async def call(self, operation: str, params: dict) -> dict:
        if self._cache_ttl > 0 and self._is_read(operation):
            key = self._cache_key(operation, params)
            hit = self._cache_get(key)
            if hit is not None:
                return hit  # type: ignore[return-value]
            result = parse_response(await self._call_with_cb(operation, params), operation)
            self._cache_set(key, result)
            return result
        result = parse_response(await self._call_with_cb(operation, params), operation)
        if self._cache_ttl > 0 and self._is_write(operation):
            self.cache_clear()
        return result

    async def call_list(self, operation: str, params: dict, item_tag: str) -> list[dict]:
        if self._cache_ttl > 0 and self._is_read(operation):
            key = self._cache_key(operation, params)
            hit = self._cache_get(key)
            if hit is not None:
                return hit  # type: ignore[return-value]
            result = parse_list_response(
                await self._call_with_cb(operation, params), operation, item_tag
            )
            self._cache_set(key, result)
            return result
        return parse_list_response(await self._call_with_cb(operation, params), operation, item_tag)

    async def call_paged(
        self, operation: str, params: dict, item_tag: str
    ) -> tuple[list[dict], dict]:
        if self._cache_ttl > 0 and self._is_read(operation):
            key = self._cache_key(operation, params)
            hit = self._cache_get(key)
            if hit is not None:
                return hit  # type: ignore[return-value]
            result = parse_paged_response(
                await self._call_with_cb(operation, params), operation, item_tag
            )
            self._cache_set(key, result)
            return result
        return parse_paged_response(
            await self._call_with_cb(operation, params), operation, item_tag
        )
