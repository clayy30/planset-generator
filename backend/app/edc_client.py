"""HTTP client for the Electrical Design Compiler (EDC) service.

The EDC (github.com/clayy30/pv-electrical-design-engine) is a separate,
independently-versioned service with its own FastAPI app. This client
treats it as exactly that - a service boundary reached over HTTP, not a
Python package import - so the two repos can be deployed, upgraded, and
tested independently. Point this at wherever the EDC is actually running
(EDC_BASE_URL env var); there is no in-process fallback in production
code, because a planset generated against a module the EDC repo happens
to have changed since last deploy is exactly the drift this integration
exists to prevent.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://localhost:8001"


class EdcClientError(RuntimeError):
    """Raised when the EDC service can't be reached, or returns an error,
    for any reason. Callers must treat this the same as "not yet
    compiled" - there is no partial/best-effort result to fall back to.
    """


class EdcClient:
    def __init__(self, base_url: str | None = None, timeout: float = 20.0):
        self.base_url = (base_url or os.environ.get("EDC_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout

    def compile(self, project_id: str, form: dict[str, Any]) -> dict[str, Any]:
        """Submits `form` (an EDC ProjectInputForm dict) under `project_id`,
        triggers compilation, and returns the full EDM export bundle (the
        same 9-key dict GET /engineering-model/{project_id} returns).
        """
        try:
            with httpx.Client(timeout=self.timeout) as client:
                r = client.post(f"{self.base_url}/project", json=form)
                r.raise_for_status()
                r = client.post(f"{self.base_url}/generate-design", json={"project_id": project_id})
                r.raise_for_status()
                r = client.get(f"{self.base_url}/engineering-model/{project_id}")
                r.raise_for_status()
                return r.json()
        except httpx.HTTPStatusError as e:
            detail = e.response.text
            try:
                detail = e.response.json().get("detail", detail)
            except Exception:
                pass
            raise EdcClientError(f"EDC returned {e.response.status_code}: {detail}") from e
        except httpx.RequestError as e:
            raise EdcClientError(f"Could not reach the EDC at {self.base_url}: {e}") from e

    def health(self) -> bool:
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(f"{self.base_url}/docs")
                return r.status_code < 500
        except httpx.RequestError:
            return False
