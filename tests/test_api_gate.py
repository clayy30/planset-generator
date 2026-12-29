"""API-level tests for the compile-before-render gate: both generation
endpoints (the saved-project one and the "ephemeral" one) must enforce
the same workflow, and editing an approved project must invalidate it.

Uses TestClient (in-process ASGI, no real network) with the EDC client
faked to run the real EDC compiler code in-process (tests/edc_in_process.py)
instead of requiring a live EDC HTTP server for the test suite.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from edc_in_process import InProcessEdcClient  # noqa: E402

import backend.app.workflow as workflow_module  # noqa: E402


@pytest.fixture
def client(monkeypatch, tmp_path):
    """Isolates project storage per test and fakes the EDC HTTP call with
    the in-process compiler, so these tests don't need a live EDC server
    and can't leak state between runs.
    """
    import backend.app.storage as storage_module
    from backend.app.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setattr(storage_module, "DATA_DIR", tmp_path / "projects")
    monkeypatch.setattr(storage_module, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(workflow_module, "EdcClient", lambda *a, **kw: InProcessEdcClient())
    return TestClient(app)


def test_saved_project_generate_is_a_draft_before_compile(client):
    preset = client.get("/api/presets/duracell-400a").json()
    rec = client.post("/api/projects", json=preset).json()
    pid = rec["id"]
    assert rec["workflow_state"] == "intake"

    gen = client.post(f"/api/projects/{pid}/generate").json()
    assert gen["release_ready"] is False
    assert gen["workflow_state"] == "intake"

    html = client.get(f"/api/projects/{pid}/planset").text
    assert "ENGINEERING REVIEW DRAFT" in html


def test_ephemeral_generate_is_also_a_draft_before_compile(client):
    """The exact asymmetry the assignment named: this endpoint used to
    skip the gate entirely because it looked like a one-shot, ephemeral
    path. It no longer does.
    """
    preset = client.get("/api/presets/eg4-gridboss").json()
    gen = client.post("/api/generate", json=preset).json()
    assert gen["release_ready"] is False
    html = client.get(gen["url"]).text
    assert "ENGINEERING REVIEW DRAFT" in html


def test_full_approval_flow_produces_a_final_packet(client):
    preset = client.get("/api/presets/duracell-400a").json()
    pid = client.post("/api/projects", json=preset).json()["id"]

    compiled = client.post(f"/api/projects/{pid}/compile").json()
    assert compiled["workflow_state"] == "compiled"
    assert compiled["architecture"] == "dc_coupled_ess"

    reviewed = client.post(f"/api/projects/{pid}/review").json()
    assert reviewed["workflow_state"] == "engineering_review"

    approved = client.post(f"/api/projects/{pid}/approve", json={"approved_by": "J. Reviewer, PE"}).json()
    assert approved["workflow_state"] == "approved"
    assert approved["approved_by"] == "J. Reviewer, PE"

    gen = client.post(f"/api/projects/{pid}/generate").json()
    assert gen["release_ready"] is True
    assert gen["workflow_state"] == "permit_packet"

    html = client.get(f"/api/projects/{pid}/planset").text
    assert "ENGINEERING REVIEW DRAFT" not in html

    rec = client.get(f"/api/projects/{pid}").json()
    assert len(rec["output_manifest"]) == 1
    assert rec["output_manifest"][0]["name"] == "planset.html"


def test_edit_after_approval_is_caught_by_the_same_gate(client):
    preset = client.get("/api/presets/duracell-400a").json()
    pid = client.post("/api/projects", json=preset).json()["id"]
    client.post(f"/api/projects/{pid}/compile")
    client.post(f"/api/projects/{pid}/review")
    client.post(f"/api/projects/{pid}/approve", json={"approved_by": "J. Reviewer, PE"})

    rec = client.get(f"/api/projects/{pid}").json()
    rec["project"]["modules"][0]["quantity"] += 2
    updated = client.put(f"/api/projects/{pid}", json=rec["project"]).json()

    assert updated["workflow_state"] == "needs_information"
    assert updated["approval"] is None

    html = client.get(f"/api/projects/{pid}/planset").text
    assert "ENGINEERING REVIEW DRAFT" in html


def test_cannot_approve_without_compiling_first(client):
    preset = client.get("/api/presets/duracell-400a").json()
    pid = client.post("/api/projects", json=preset).json()["id"]
    r = client.post(f"/api/projects/{pid}/approve", json={"approved_by": "Someone"})
    assert r.status_code == 409


def test_cannot_approve_without_naming_a_reviewer(client):
    preset = client.get("/api/presets/duracell-400a").json()
    pid = client.post("/api/projects", json=preset).json()["id"]
    client.post(f"/api/projects/{pid}/compile")
    client.post(f"/api/projects/{pid}/review")
    r = client.post(f"/api/projects/{pid}/approve", json={"approved_by": ""})
    assert r.status_code == 409
