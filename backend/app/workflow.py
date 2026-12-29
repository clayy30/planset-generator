"""Deterministic project workflow and the compile-before-render gate.

    Intake -> Needs information -> Compiled -> Engineering review ->
    Approved -> Permit packet

Both generation endpoints (POST /api/generate, POST /api/projects/{id}/
generate) and the view endpoint (GET /api/projects/{id}/planset) must
check is_release_ready() before producing a release-grade packet - never
independently decide a project is "done" on their own. An edit to the
project after approval invalidates that approval (the input_hash no
longer matches); this module never lets a stale approval silently stand
in for a fresh one.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Optional

from .edc_bridge import EdcBridgeError, project_input_to_edc_form
from .edc_client import EdcClient, EdcClientError
from .edm_bridge import EdmImportError, edm_bundle_to_project_input
from .models import ApprovalRecord, CompileRecord, ProjectInput, ProjectRecord, WorkflowState


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_input_hash(project: ProjectInput) -> str:
    """Deterministic content hash: the same project data always produces
    the same hash, independent of field insertion order. Used both to
    detect staleness (an edit after approval/compile) and to prove, in
    tests, that identical inputs compile to identical normalized output.
    """
    canonical = json.dumps(project.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _merge_edc_authoritative_fields(existing: ProjectInput, edc_derived: ProjectInput) -> ProjectInput:
    """The EDC is authoritative for electrical topology, calculations, and
    equipment selection (modules/inverters/batteries/strings/
    interconnection/backup mode) - those fields are replaced wholesale
    with what the EDC produced. Everything the EDC doesn't model at all
    (roof/structural geometry, meta/address, pricing-adjacent notes,
    critical loads, custom_title) is preserved from the existing record
    untouched: the EDC never overwrites site/structural evidence it never
    saw.
    """
    merged = existing.model_copy(deep=True)
    merged.modules = edc_derived.modules
    merged.inverters = edc_derived.inverters
    merged.batteries = edc_derived.batteries
    if edc_derived.strings:
        merged.strings = edc_derived.strings
    merged.service.interconnection = edc_derived.service.interconnection
    merged.service.backup_mode = edc_derived.service.backup_mode
    if edc_derived.service.backfeed_breaker_a is not None:
        merged.service.backfeed_breaker_a = edc_derived.service.backfeed_breaker_a
    merged.notes_electrical = edc_derived.notes_electrical
    combined_construction = list(existing.notes_construction)
    for note in edc_derived.notes_construction:
        if note not in combined_construction:
            combined_construction.append(note)
    merged.notes_construction = combined_construction
    return merged


def _validation_checklist(edm_bundle: dict[str, Any]) -> list[str]:
    checklist = []
    for result in edm_bundle.get("validation.json", {}).get("results", []):
        if result["status"] in ("FAIL", "ENGINEERING_INPUT_REQUIRED"):
            missing_input = result.get("missing_input")
            label = missing_input["missing_item"] if missing_input else None
            checklist.append(f"[{result['status']}] {(label + ': ') if label else ''}{result['message']}")
    return checklist


def compile_project(rec: ProjectRecord, edc_client: Optional[EdcClient] = None) -> ProjectRecord:
    """Runs rec.project through the EDC and merges the result back in.
    Always leaves rec.workflow_state in NEEDS_INFORMATION or COMPILED -
    never leaves it unexamined, and always invalidates any prior approval,
    since a fresh compile means the data is being treated as changed
    (even a no-op recompile must be re-approved; approval is a decision
    about specific content, not a standing trust in "this project").
    """
    client = edc_client or EdcClient()
    input_hash = compute_input_hash(rec.project)
    rec.approval = None

    try:
        form, bridge_notes = project_input_to_edc_form(rec.project, project_id=rec.id)
    except EdcBridgeError as e:
        rec.workflow_state = WorkflowState.NEEDS_INFORMATION
        rec.compile = CompileRecord(
            compiled_at=_now(),
            input_hash=input_hash,
            missing_checklist=[str(e)],
        )
        return rec

    try:
        edm_bundle = client.compile(rec.id, form)
    except EdcClientError as e:
        rec.workflow_state = WorkflowState.NEEDS_INFORMATION
        rec.compile = CompileRecord(
            compiled_at=_now(),
            input_hash=input_hash,
            missing_checklist=[f"Could not reach the Electrical Design Compiler: {e}"],
            bridge_notes=bridge_notes,
        )
        return rec

    architecture = edm_bundle.get("topology.json", {}).get("architecture")
    overall_status = edm_bundle.get("validation.json", {}).get("overall_status")
    schema_version = edm_bundle.get("schema_version.json", {}).get("schema_version")
    checklist = list(bridge_notes) + _validation_checklist(edm_bundle)

    rec.compile = CompileRecord(
        compiled_at=_now(),
        input_hash=input_hash,
        edc_schema_version=schema_version,
        architecture=architecture,
        overall_status=overall_status,
        missing_checklist=checklist,
        bridge_notes=bridge_notes,
        edm_snapshot=edm_bundle,
    )

    if architecture is None or overall_status == "FAIL":
        rec.workflow_state = WorkflowState.NEEDS_INFORMATION
        return rec

    try:
        edc_derived = edm_bundle_to_project_input(edm_bundle)
    except EdmImportError as e:
        rec.workflow_state = WorkflowState.NEEDS_INFORMATION
        rec.compile.missing_checklist = checklist + [f"[ENGINEERING_INPUT_REQUIRED] {e}"]
        return rec

    rec.project = _merge_edc_authoritative_fields(rec.project, edc_derived)
    # The input_hash recorded on this compile must describe what's actually
    # stored in rec.project now (post-merge), since that's what approval and
    # future staleness checks will re-hash and compare against - not the
    # pre-merge snapshot that was actually sent to the EDC.
    rec.compile.input_hash = compute_input_hash(rec.project)
    rec.workflow_state = WorkflowState.COMPILED
    return rec


def start_engineering_review(rec: ProjectRecord) -> ProjectRecord:
    if rec.workflow_state is not WorkflowState.COMPILED:
        raise ValueError(f"Cannot start engineering review from state '{rec.workflow_state.value}'; project must be COMPILED first.")
    rec.workflow_state = WorkflowState.ENGINEERING_REVIEW
    return rec


def approve_project(rec: ProjectRecord, approved_by: str) -> ProjectRecord:
    """Requires the project to currently be under ENGINEERING_REVIEW and
    for its content to be unchanged since that review's compile - an edit
    made mid-review must be caught here, not waved through.
    """
    if rec.workflow_state is not WorkflowState.ENGINEERING_REVIEW:
        raise ValueError(f"Cannot approve from state '{rec.workflow_state.value}'; project must be under ENGINEERING_REVIEW first.")
    if rec.compile is None:
        raise ValueError("Cannot approve a project with no compile record.")
    current_hash = compute_input_hash(rec.project)
    if current_hash != rec.compile.input_hash:
        raise ValueError("Project content has changed since it was compiled; recompile before approving.")
    if not approved_by or not approved_by.strip():
        raise ValueError("approved_by is required - approval must name a reviewer, never be anonymous.")

    rec.revision += 1
    rec.approval = ApprovalRecord(
        approved_by=approved_by.strip(),
        approved_at=_now(),
        input_hash=current_hash,
        revision=rec.revision,
    )
    rec.workflow_state = WorkflowState.APPROVED
    return rec


def is_release_ready(rec: ProjectRecord) -> bool:
    """True only when the project is approved (or already packeted) AND
    its content still hashes to exactly what was approved. An edit after
    approval - even one that doesn't look electrically significant -
    makes this False until re-approved; there is no partial trust.
    """
    if rec.workflow_state not in (WorkflowState.APPROVED, WorkflowState.PERMIT_PACKET):
        return False
    if rec.approval is None:
        return False
    return rec.approval.input_hash == compute_input_hash(rec.project)


def invalidate_if_stale(rec: ProjectRecord) -> ProjectRecord:
    """Called after any edit to rec.project. If the project had advanced
    past COMPILED (i.e. had a compile and/or approval on file) and the
    content no longer matches what was compiled/approved, step the state
    back down and drop the approval - never leave a WorkflowState label
    that no longer matches the data it's describing.
    """
    if rec.compile is None:
        return rec
    current_hash = compute_input_hash(rec.project)
    if current_hash == rec.compile.input_hash:
        return rec
    rec.approval = None
    if rec.workflow_state in (WorkflowState.ENGINEERING_REVIEW, WorkflowState.APPROVED, WorkflowState.PERMIT_PACKET, WorkflowState.COMPILED):
        rec.workflow_state = WorkflowState.NEEDS_INFORMATION
    return rec


def missing_info_checklist(rec: ProjectRecord) -> list[str]:
    """The exact list to show on a review-draft banner. Always non-empty
    when the project isn't release-ready, so a reviewer never sees a
    blank "something's missing" with no indication of what.
    """
    if rec.compile is None:
        return ["This project has not yet been compiled through the Electrical Design Compiler."]

    # Staleness (content changed since the last compile) takes priority
    # over everything else - a workflow_state of NEEDS_INFORMATION left
    # over from before the edit would otherwise show an outdated reason.
    if compute_input_hash(rec.project) != rec.compile.input_hash:
        return [
            "This project was edited after its last compile/approval; the compiled result is stale. "
            "Recompile (and re-approve, if it was previously approved) before this can be released."
        ]

    if rec.workflow_state is WorkflowState.NEEDS_INFORMATION:
        return rec.compile.missing_checklist or ["Compile did not produce a usable design; see compile record."]

    if not is_release_ready(rec):
        return ["This project has been compiled but not yet approved by an engineering reviewer."]

    return []
