"""Stand-in for the legacy SOAP backend. In-memory, for development and tests only."""

import itertools
import os
import xml.etree.ElementTree as ET

from defusedxml.ElementTree import fromstring
from fastapi import FastAPI, Request, Response

from app.soap import SOAP12_ENV, SOAP_ENV, build_envelope

NS = os.getenv("SOAP_NAMESPACE", "http://example.com/legacy/customer")


def create_mock() -> FastAPI:
    app = FastAPI()
    ids = itertools.count(1002)
    db = {
        "C-1001": {
            "CustomerId": "C-1001",
            "Name": "Asha Rao",
            "Email": "asha@example.com",
            "Status": "ACTIVE",
        }
    }

    def reply(operation: str, data: dict) -> Response:
        return Response(build_envelope(f"{operation}Response", NS, data), media_type="text/xml")

    def fault(code: str, message: str) -> Response:
        env = ET.Element(f"{{{SOAP_ENV}}}Envelope")
        node = ET.SubElement(ET.SubElement(env, f"{{{SOAP_ENV}}}Body"), f"{{{SOAP_ENV}}}Fault")
        ET.SubElement(node, "faultcode").text = f"soapenv:{code}"
        ET.SubElement(node, "faultstring").text = message
        return Response(ET.tostring(env), status_code=500, media_type="text/xml")

    def reply_list(
        operation: str, items: list[dict], item_tag: str, meta: dict | None = None
    ) -> Response:
        env = ET.Element(f"{{{SOAP_ENV}}}Envelope")
        parent = ET.SubElement(
            ET.SubElement(env, f"{{{SOAP_ENV}}}Body"), f"{{{NS}}}{operation}Response"
        )
        for key, value in (meta or {}).items():
            ET.SubElement(parent, f"{{{NS}}}{key}").text = str(value)
        for item_data in items:
            item = ET.SubElement(parent, f"{{{NS}}}{item_tag}")
            for key, value in item_data.items():
                ET.SubElement(item, f"{{{NS}}}{key}").text = str(value)
        return Response(
            ET.tostring(env, encoding="utf-8", xml_declaration=True), media_type="text/xml"
        )

    @app.post("/soap")
    async def soap(request: Request):
        root = fromstring(await request.body())
        # Accept both SOAP 1.1 and SOAP 1.2 envelopes; Header (WS-Security etc.) is ignored.
        body = root.find(f"{{{SOAP_ENV}}}Body")
        if body is None:
            body = root.find(f"{{{SOAP12_ENV}}}Body")
        op = body[0]
        name = op.tag.rsplit("}", 1)[-1]
        p = {c.tag.rsplit("}", 1)[-1]: c.text or "" for c in op}
        if name == "GetCustomer":
            row = db.get(p["CustomerId"])
            return reply(name, row) if row else fault("Client.NotFound", "No such customer")
        if name == "CreateCustomer":
            if any(r["Email"].lower() == p["Email"].lower() for r in db.values()):
                return fault("Client.Duplicate", "Email already registered")
            cid = f"C-{next(ids)}"
            db[cid] = {
                "CustomerId": cid,
                "Name": p["Name"],
                "Email": p["Email"],
                "Status": "ACTIVE",
            }
            return reply(name, db[cid])
        if name == "Ping":
            return reply(name, {"Pong": "true"})
        if name == "ListCustomers":
            status_filter = p.get("Status", "")
            all_rows = [r for r in db.values() if not status_filter or r["Status"] == status_filter]
            offset = int(p.get("Offset", 0))
            limit = int(p.get("Limit", len(all_rows)))
            page = all_rows[offset : offset + limit]
            return reply_list(name, page, "Customer", meta={"Total": str(len(all_rows))})
        if name == "UpdateCustomer":
            row = db.get(p["CustomerId"])
            if not row:
                return fault("Client.NotFound", "No such customer")
            if any(
                cid != p["CustomerId"] and r["Email"].lower() == p["Email"].lower()
                for cid, r in db.items()
            ):
                return fault("Client.Duplicate", "Email already registered")
            db[p["CustomerId"]] = {**row, "Name": p["Name"], "Email": p["Email"]}
            return reply(name, db[p["CustomerId"]])
        if name == "DeleteCustomer":
            if p["CustomerId"] not in db:
                return fault("Client.NotFound", "No such customer")
            del db[p["CustomerId"]]
            return reply(name, {"Deleted": "true"})
        return fault("Client", "Unknown operation")

    return app


app = create_mock()
