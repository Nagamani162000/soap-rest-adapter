"""Stand-in for the legacy SOAP backend. In-memory, for development and tests only."""
import itertools
import os
import xml.etree.ElementTree as ET

from defusedxml.ElementTree import fromstring
from fastapi import FastAPI, Request, Response

from app.soap import SOAP_ENV, build_envelope

NS = os.getenv("SOAP_NAMESPACE", "http://example.com/legacy/customer")


def create_mock() -> FastAPI:
    app = FastAPI()
    ids = itertools.count(1002)
    db = {"C-1001": {"CustomerId": "C-1001", "Name": "Asha Rao",
                     "Email": "asha@example.com", "Status": "ACTIVE"}}

    def reply(operation: str, data: dict) -> Response:
        return Response(build_envelope(f"{operation}Response", NS, data), media_type="text/xml")

    def fault(code: str, message: str) -> Response:
        env = ET.Element(f"{{{SOAP_ENV}}}Envelope")
        node = ET.SubElement(ET.SubElement(env, f"{{{SOAP_ENV}}}Body"), f"{{{SOAP_ENV}}}Fault")
        ET.SubElement(node, "faultcode").text = f"soapenv:{code}"
        ET.SubElement(node, "faultstring").text = message
        return Response(ET.tostring(env), status_code=500, media_type="text/xml")

    @app.post("/soap")
    async def soap(request: Request):
        op = fromstring(await request.body()).find(f"{{{SOAP_ENV}}}Body")[0]
        name = op.tag.rsplit("}", 1)[-1]
        p = {c.tag.rsplit("}", 1)[-1]: c.text or "" for c in op}
        if name == "GetCustomer":
            row = db.get(p["CustomerId"])
            return reply(name, row) if row else fault("Client.NotFound", "No such customer")
        if name == "CreateCustomer":
            if any(r["Email"].lower() == p["Email"].lower() for r in db.values()):
                return fault("Client.Duplicate", "Email already registered")
            cid = f"C-{next(ids)}"
            db[cid] = {"CustomerId": cid, "Name": p["Name"], "Email": p["Email"], "Status": "ACTIVE"}
            return reply(name, db[cid])
        return fault("Client", "Unknown operation")

    return app


app = create_mock()
