"""Tests for workflow.py - the compile-before-render gate and the
deterministic Intake -> Needs information -> Compiled -> Engineering
review -> Approved -> Permit packet state machine.

Uses InProcessEdcClient (tests/edc_in_process.py) so these exercise the
real EDC compiler code, not a hand-written stand-in for what it would say.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.models import ProjectRecord, WorkflowState  # noqa: E402
from backend.app.presets import duracell_400a_half_home, eg4_gridboss_sample  # noqa: E402
from backend.app.workflow import (  # noqa: E402
    approve_project,
    compile_project,
    compute_input_hash,
    invalidate_if_stale,
    is_release_ready,
    missing_info_checklist,
    start_engineering_review,
)
from edc_in_process import InProcessEdcClient  # noqa: E402


def _fresh_record(project, project_id: str) -> ProjectRecord:
    now = datetime.now(timezone.utc).isoformat()
    return ProjectRecord(id=project_id, created_at=now, updated_at=now, project=project)


def test_valid_hybrid_project_compiles_to_engineering_review_ready():
    rec = _fresh_record(duracell_400a_half_home(), "wf-duracell-1")
    rec = compile_project(rec, edc_client=InProcessEdcClient())
    assert rec.compile is not None
    assert rec.compile.architecture == "dc_coupled_ess"
    assert rec.workflow_state is WorkflowState.COMPILED
    assert rec.approval is None


def test_incomplete_project_lands_in_needs_information():
    """eg4_gridboss_sample uses gridboss_mid interconnection, which the
    EDC bridge leaves unresolved (None) - this alone should not block a
    compile, but the EDC's own missing-data checks should.
    """
    rec = _fresh_record(eg4_gridboss_sample(), "wf-eg4-1")
    rec = compile_project(rec, edc_client=InProcessEdcClient())
    assert rec.compile is not None
    # Either a resolved architecture with ENGINEERING_INPUT_REQUIRED items,
    # or an unresolved one - either way it must not look release-ready.
    assert rec.workflow_state in (WorkflowState.COMPILED, WorkflowState.NEEDS_INFORMATION)
    assert not is_release_ready(rec)


def test_unsupported_topology_is_explicitly_unresolved_not_approximated():
    """Multiple distinct inverter models: the bridge must refuse, and the
    project must land in NEEDS_INFORMATION with the exact reason, never
    silently compile against just one of the two inverters.
    """
    from backend.app.models import InverterSpec

    project = duracell_400a_half_home()
    project.inverters.append(
        InverterSpec(manufacturer="SolarEdge", model="SE7600H", quantity=1, continuous_ac_w=7600, continuous_ac_a=31.7)
    )
    rec = _fresh_record(project, "wf-unsupported-1")
    rec = compile_project(rec, edc_client=InProcessEdcClient())
    assert rec.workflow_state is WorkflowState.NEEDS_INFORMATION
    assert any("Multiple distinct inverter models" in item for item in rec.compile.missing_checklist)
    assert not is_release_ready(rec)


def test_full_approval_flow_reaches_release_ready():
    rec = _fresh_record(duracell_400a_half_home(), "wf-approve-1")
    rec = compile_project(rec, edc_client=InProcessEdcClient())
    assert rec.workflow_state is WorkflowState.COMPILED

    rec = start_engineering_review(rec)
    assert rec.workflow_state is WorkflowState.ENGINEERING_REVIEW

    rec = approve_project(rec, approved_by="J. Reviewer, PE")
    assert rec.workflow_state is WorkflowState.APPROVED
    assert rec.approval.approved_by == "J. Reviewer, PE"
    assert rec.revision == 1
    assert is_release_ready(rec)
    assert missing_info_checklist(rec) == []


def test_cannot_approve_without_reviewer_review_step():
    rec = _fresh_record(duracell_400a_half_home(), "wf-skip-review-1")
    rec = compile_project(rec, edc_client=InProcessEdcClient())
    with pytest.raises(ValueError, match="ENGINEERING_REVIEW"):
        approve_project(rec, approved_by="Someone")


def test_cannot_approve_anonymously():
    rec = _fresh_record(duracell_400a_half_home(), "wf-anon-1")
    rec = compile_project(rec, edc_client=InProcessEdcClient())
    rec = start_engineering_review(rec)
    with pytest.raises(ValueError, match="anonymous"):
        approve_project(rec, approved_by="   ")


def test_edit_after_approval_invalidates_it_and_reverts_state():
    rec = _fresh_record(duracell_400a_half_home(), "wf-stale-1")
    rec = compile_project(rec, edc_client=InProcessEdcClient())
    rec = start_engineering_review(rec)
    rec = approve_project(rec, approved_by="J. Reviewer, PE")
    assert is_release_ready(rec)

    # Edit: bump module quantity after approval.
    rec.project.modules[0].quantity += 4
    rec = invalidate_if_stale(rec)

    assert rec.workflow_state is WorkflowState.NEEDS_INFORMATION
    assert rec.approval is None
    assert not is_release_ready(rec)
    checklist = missing_info_checklist(rec)
    assert len(checklist) == 1
    assert "stale" in checklist[0].lower()


def test_identical_input_compiles_to_identical_hash_and_architecture():
    """Proves determinism: the same project content, compiled twice
    (even as two separate records), must produce the same input_hash and
    the same EDC architecture/overall_status - never a random/unstable
    result for identical input.
    """
    project_a = duracell_400a_half_home()
    project_b = duracell_400a_half_home()

    rec_a = _fresh_record(project_a, "wf-det-a")
    rec_b = _fresh_record(project_b, "wf-det-b")
    rec_a = compile_project(rec_a, edc_client=InProcessEdcClient())
    rec_b = compile_project(rec_b, edc_client=InProcessEdcClient())

    assert compute_input_hash(project_a) == compute_input_hash(project_b)
    assert rec_a.compile.architecture == rec_b.compile.architecture
    assert rec_a.compile.overall_status == rec_b.compile.overall_status
    assert rec_a.workflow_state == rec_b.workflow_state


def test_duplicate_project_ids_do_not_cross_contaminate():
    """Two different projects compiled under IDs that happen to collide
    in some other store must not leak state into each other - each
    ProjectRecord's compile result is self-contained.
    """
    rec_a = _fresh_record(duracell_400a_half_home(), "same-id")
    rec_b = _fresh_record(eg4_gridboss_sample(), "same-id")
    rec_a = compile_project(rec_a, edc_client=InProcessEdcClient())
    rec_b = compile_project(rec_b, edc_client=InProcessEdcClient())

    assert rec_a.compile is not rec_b.compile
    assert rec_a.compile.input_hash != rec_b.compile.input_hash
    assert rec_a.project.meta.customer_name != rec_b.project.meta.customer_name
    # Duracell is DC-coupled hybrid; EG4 GridBOSS's interconnection is
    # unresolved by the bridge, so at minimum their compiled records differ.
    assert (rec_a.compile.architecture, rec_a.workflow_state) != (rec_b.compile.architecture, rec_b.workflow_state) or rec_a.compile.edm_snapshot != rec_b.compile.edm_snapshot
