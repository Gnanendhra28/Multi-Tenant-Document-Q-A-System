"""Locust load test suite (separate from pytest unit tests).

Usage:
  QA_TENANT="Northstar Analytics" QA_USERNAME="user" QA_PASSWORD="pass" \
    locust -f scripts/load_test_locust.py --host http://127.0.0.1:8000 --headless -u 10 -r 2 -t 30s
"""
from __future__ import annotations

import os
import time
import uuid
from locust import HttpUser, between, task  # type: ignore[import-not-found]  # Optional standalone Locust load-testing tool


class TenantQAUser(HttpUser):
    wait_time = between(0.2, 1.0)
    token: str = ""
    _seeded: bool = False

    def on_start(self) -> None:
        resp = self.client.post(
            "/v1/login",
            json={
                "tenant": os.getenv("QA_TENANT", "Northstar Analytics"),
                "username": os.getenv("QA_USERNAME", "admin"),
                "password": os.getenv("QA_PASSWORD", ""),
            },
            name="/v1/login",
        )
        if resp.status_code == 200:
            self.token = resp.json()["access_token"]

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    @task(1)
    def sync_and_async_upload(self) -> None:
        if not self.token:
            return
        stamp = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
        self.client.post(
            "/v1/uploads",
            headers=self._headers() | {"X-Filename": f"locust_sync_{stamp}.txt", "Content-Type": "text/plain"},
            data=f"Locust sync doc {stamp}: escalation desk SLA is 15 minutes.".encode(),
            name="/v1/uploads",
        )
        job = self.client.post(
            "/v1/jobs",
            headers=self._headers() | {"X-Filename": f"locust_async_{stamp}.txt", "Content-Type": "text/plain"},
            data=f"Locust async doc {stamp}: backup retention is 30 days.".encode(),
            name="/v1/jobs",
        )
        if job.status_code == 202:
            jid = job.json()["id"]
            self.client.get(f"/v1/jobs/{jid}", headers=self._headers(), name="/v1/jobs/{id}")

    @task(2)
    def list_documents(self) -> None:
        if not self.token:
            return
        self.client.get("/v1/documents", headers=self._headers(), name="/v1/documents")

    @task(4)
    def concurrent_search(self) -> None:
        if not self.token:
            return
        self.client.post(
            "/v1/search",
            headers=self._headers(),
            json={"query": "escalation desk SLA", "k": 5},
            name="/v1/search",
        )

    @task(3)
    def concurrent_ask(self) -> None:
        if not self.token:
            return
        self.client.post(
            "/v1/ask",
            headers=self._headers(),
            json={"question": "What is the escalation desk SLA?"},
            name="/v1/ask",
        )
