"""Protocol layer: build SOAP 1.1 envelopes, send them, parse the replies."""
import xml.etree.ElementTree as ET  # used only to BUILD XML

import httpx
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring  # safe parsing of backend XML

SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
ET.register_namespace("soapenv", SOAP_ENV)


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


def build_envelope(operation: str, namespace: str, params: dict) -> bytes:
    envelope = ET.Element(f"{{{SOAP_ENV}}}Envelope")
    body = ET.SubElement(envelope, f"{{{SOAP_ENV}}}Body")
    op = ET.SubElement(body, f"{{{namespace}}}{operation}")
    for key, value in params.items():
        # Assigning .text escapes <, > and &, so input cannot inject markup.
        ET.SubElement(op, f"{{{namespace}}}{key}").text = str(value)
    return ET.tostring(envelope, encoding="utf-8", xml_declaration=True)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_response(content: bytes, operation: str) -> dict:
    """Return the fields of <{operation}Response> as a flat dict."""
    try:
        root = fromstring(content, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException, ValueError) as exc:
        raise SoapTransportError("Backend returned invalid XML") from exc

    body = root.find(f"{{{SOAP_ENV}}}Body")
    if body is None or len(body) == 0:
        raise SoapTransportError("Backend reply has no SOAP Body")

    first = body[0]
    if first.tag == f"{{{SOAP_ENV}}}Fault":
        fields = {_local(c.tag): (c.text or "") for c in first}
        raise SoapFault(fields.get("faultcode", "Server"), fields.get("faultstring", "Unknown fault"))
    if _local(first.tag) != f"{operation}Response":
        raise SoapTransportError(f"Unexpected reply element: {_local(first.tag)}")
    return {_local(c.tag): (c.text or "") for c in first}


class SoapClient:
    def __init__(self, http: httpx.AsyncClient, url: str, namespace: str):
        self.http, self.url, self.namespace = http, url, namespace

    async def call(self, operation: str, params: dict) -> dict:
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f'"{self.namespace}/{operation}"',
        }
        payload = build_envelope(operation, self.namespace, params)
        # No automatic retries: a retried create could make a duplicate record.
        try:
            response = await self.http.post(self.url, content=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise SoapTimeout("Backend timed out") from exc
        except httpx.HTTPError as exc:
            raise SoapTransportError("Could not reach backend") from exc

        # SOAP 1.1 sends Faults with HTTP 500, so those bodies must still be parsed.
        if response.status_code not in (200, 500):
            raise SoapTransportError(f"Backend returned HTTP {response.status_code}")
        return parse_response(response.content, operation)
