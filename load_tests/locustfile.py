"""
Locust load-test suite for the SOAP-to-REST Adapter.

Usage:
    # Headless (CI / quick smoke):
    locust -f load_tests/locustfile.py --headless -u 20 -r 5 --run-time 60s \
           --host http://localhost:8000

    # Interactive web UI:
    locust -f load_tests/locustfile.py --host http://localhost:8000

Environment variables:
    ADAPTER_API_KEY   API key to send in X-API-Key header (default: "")
"""

import os
import random
import string

from locust import HttpUser, between, task

_API_KEY = os.getenv("ADAPTER_API_KEY", "")
_HEADERS = {"X-API-Key": _API_KEY} if _API_KEY else {}

# Shared pool of created customer IDs so GET/PUT/DELETE can reference real records.
_created_ids: list[str] = []


def _random_email() -> str:
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    return f"load_{suffix}@test.invalid"


class AdapterUser(HttpUser):
    """Simulates a frontend client hitting the adapter."""

    wait_time = between(0.3, 1.5)
    host = "http://localhost:8000"

    # --- Read-heavy tasks (weight 5) ---

    @task(5)
    def list_customers(self) -> None:
        offset = random.randint(0, 2) * 20
        self.client.get(
            f"/customers?offset={offset}&limit=20",
            headers=_HEADERS,
            name="/customers [list]",
        )

    @task(3)
    def get_customer(self) -> None:
        cid = random.choice(_created_ids) if _created_ids else "C001"
        self.client.get(
            f"/customers/{cid}",
            headers=_HEADERS,
            name="/customers/{id} [get]",
        )

    # --- Write tasks (weight 1 each) ---

    @task(1)
    def create_customer(self) -> None:
        resp = self.client.post(
            "/customers",
            json={"name": "Load Test User", "email": _random_email()},
            headers=_HEADERS,
            name="/customers [create]",
        )
        if resp.status_code == 201:
            cid = resp.json().get("id")
            if cid:
                _created_ids.append(cid)
                # Cap pool size to avoid unbounded growth in long runs.
                if len(_created_ids) > 500:
                    _created_ids.pop(0)

    @task(1)
    def update_customer(self) -> None:
        if not _created_ids:
            return
        cid = random.choice(_created_ids)
        self.client.put(
            f"/customers/{cid}",
            json={"name": "Updated Name", "email": _random_email()},
            headers=_HEADERS,
            name="/customers/{id} [update]",
        )

    # --- Infrastructure tasks (weight 2) ---

    @task(2)
    def health_live(self) -> None:
        self.client.get("/health/live", name="/health/live")
