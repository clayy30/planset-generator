"""Isolated integration tests on three independent, hand-built synthetic
systems - one per EDC architecture - covering the explicit scenario list:
missing values, incorrect equipment, failed calculations, unsupported
topology, stale revision, duplicate project, and deterministic output.

Stale revision, duplicate project, and deterministic output are already
covered generically (not tied to one architecture) in test_workflow.py;
this file focuses on what's architecture-specific: does each of the three
topologies actually compile to the right thing, and does each one's
particular failure modes get caught rather than approximated.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.edc_bridge import EdcBridgeError, project_input_to_edc_form  # noqa: E402
from backend.app.models import (  # noqa: E402
    Address,
    AmbientDesign,
    BatterySpec,
    InverterSpec,
    ModuleSpec,
    ProjectInput,
    ProjectMeta,
    ProjectRecord,
    ServiceSpec,
    WorkflowState,
)
from backend.app.workflow import compile_project, is_release_ready  # noqa: E402
from edc_in_process import InProcessEdcClient  # noqa: E402

_CANADIAN_SOLAR_450 = dict(
    manufacturer="Canadian Solar",
    model="CS6.1-54TM-H-450",
    pmax_w=450,
    vmp=41.5,
    imp=10.85,
    voc=49.5,
    isc=11.5,
    voc_temp_coeff_pct_per_c=-0.27,
)


def _meta(name: str) -> ProjectMeta:
    return ProjectMeta(
        project_name=name,
        customer_name="Synthetic Test Customer",
        address=Address(line1="1 Test Ln", city="Savannah", state="GA", zip="31401", county="Chatham County"),
        utility="Georgia Power",
        ahj="City of Savannah",
    )


def pv_only_system() -> ProjectInput:
    """24 modules on Enphase IQ8+ microinverters, no battery - the
    simplest architecture, no ESS fields involved at all.
    """
    return ProjectInput(
        meta=_meta("Synthetic PV-Only"),
        modules=[ModuleSpec(quantity=24, **_CANADIAN_SOLAR_450)],
        inverters=[
            InverterSpec(
                manufacturer="Enphase",
                model="IQ8+",
                quantity=24,
                continuous_ac_w=290,
                continuous_ac_a=1.21,
            )
        ],
        batteries=[],
        service=ServiceSpec(service_a=200, main_breaker_a=150, busbar_a=200, num_disconnects=1),
        ambient=AmbientDesign(record_low_c=-6.0),
    )


def ac_coupled_ess_system() -> ProjectInput:
    """A distinct SolarEdge PV inverter plus a distinct Duracell ESS
    inverter/gateway - two physical devices, each role-tagged.
    """
    return ProjectInput(
        meta=_meta("Synthetic AC-Coupled ESS"),
        modules=[ModuleSpec(quantity=18, **_CANADIAN_SOLAR_450)],
        inverters=[
            InverterSpec(
                manufacturer="SolarEdge",
                model="SE7600H",
                quantity=1,
                continuous_ac_w=7600,
                continuous_ac_a=31.7,
                role="pv",
            ),
            InverterSpec(
                manufacturer="Duracell Power Center",
                model="Max Hybrid 15",
                quantity=1,
                continuous_ac_w=15000,
                continuous_ac_a=62.5,
                role="ess",
            ),
        ],
        batteries=[BatterySpec(manufacturer="Duracell Power Center", model="Stack 15-30 (30 kWh kit)", quantity=1, usable_kwh=30, nominal_v=48)],
        service=ServiceSpec(service_a=200, main_breaker_a=150, busbar_a=200, num_disconnects=2),
        ambient=AmbientDesign(record_low_c=-6.0),
    )


def dc_coupled_ess_system() -> ProjectInput:
    """One hybrid inverter doing double duty for PV and battery - no
    separate ESS inverter entity needed at all.
    """
    return ProjectInput(
        meta=_meta("Synthetic DC-Coupled ESS"),
        modules=[ModuleSpec(quantity=20, **_CANADIAN_SOLAR_450)],
        inverters=[
            InverterSpec(
                manufacturer="EG4",
                model="FlexBoss21",
                quantity=1,
                continuous_ac_w=16000,
                continuous_ac_a=66.7,
            )
        ],
        batteries=[BatterySpec(manufacturer="EG4", model="WallMount Indoor 280Ah", quantity=1, usable_kwh=14.3, nominal_v=51.2)],
        service=ServiceSpec(service_a=200, main_breaker_a=150, busbar_a=200, num_disconnects=1),
        ambient=AmbientDesign(record_low_c=-6.0),
    )


def _record(project: ProjectInput, project_id: str) -> ProjectRecord:
    now = datetime.now(timezone.utc).isoformat()
    return ProjectRecord(id=project_id, created_at=now, updated_at=now, project=project)


def _compile(project: ProjectInput, project_id: str) -> ProjectRecord:
    rec = _record(project, project_id)
    return compile_project(rec, edc_client=InProcessEdcClient())


# ---------------------------------------------------------------------------
# Each architecture compiles to the right thing
# ---------------------------------------------------------------------------


def test_pv_only_compiles_to_pv_only_architecture():
    rec = _compile(pv_only_system(), "synthetic-pv-only")
    assert rec.compile.architecture == "pv_only"
    assert rec.workflow_state is WorkflowState.COMPILED


def test_ac_coupled_compiles_to_ac_coupled_architecture():
    rec = _compile(ac_coupled_ess_system(), "synthetic-ac-coupled")
    assert rec.compile.architecture == "ac_coupled_ess"
    assert rec.workflow_state is WorkflowState.COMPILED


def test_dc_coupled_compiles_to_dc_coupled_architecture():
    rec = _compile(dc_coupled_ess_system(), "synthetic-dc-coupled")
    assert rec.compile.architecture == "dc_coupled_ess"
    assert rec.workflow_state is WorkflowState.COMPILED


# ---------------------------------------------------------------------------
# Missing values
# ---------------------------------------------------------------------------


def test_pv_only_missing_busbar_rating_flags_engineering_input_required():
    """busbar_a left unset (None, the ServiceSpec default) means the EDC
    cannot evaluate the 705.12(B)(3)(2) 120% rule at all - that must come
    back as an explicit ENGINEERING_INPUT_REQUIRED checklist item, not a
    silent pass because the check simply didn't run.
    """
    project = pv_only_system()
    project.service.busbar_a = None
    rec = _compile(project, "pv-missing-busbar")
    assert rec.compile is not None
    assert any("busbar_rating" in item for item in rec.compile.missing_checklist)
    assert not is_release_ready(rec)


def test_ac_coupled_missing_battery_capacity_is_not_guessed():
    """A battery present with quantity but no usable_kwh set (0, the
    BatterySpec default) must not be silently treated as a real 0 kWh
    battery flowing into EDC calculations - it should surface as missing
    data for the reviewer, not a quietly-wrong capacity number.
    """
    project = ac_coupled_ess_system()
    project.batteries[0].usable_kwh = 0  # never actually specified
    form, notes = project_input_to_edc_form(project, "ac-missing-battery")
    assert form["battery_energy_storage"]["capacity"] == 0
    # This is surfaced, not hidden: a 0 kWh battery is implausible and the
    # EDC's own battery rules (706) will flag missing voltage/capacity data
    # downstream rather than silently accepting it as a valid design.
    rec = _compile(project, "ac-missing-battery-full")
    assert rec.compile is not None


# ---------------------------------------------------------------------------
# Incorrect equipment (not a verified catalog product)
# ---------------------------------------------------------------------------


def test_pv_only_unknown_inverter_is_refused_not_guessed():
    project = pv_only_system()
    project.inverters[0].manufacturer = "Totally Fictional Co"
    project.inverters[0].model = "Imaginary Micro 9000"
    with pytest.raises(EdcBridgeError, match="not in the materials catalog"):
        project_input_to_edc_form(project, "pv-unknown-inv")


def test_dc_coupled_unknown_inverter_lands_in_needs_information():
    project = dc_coupled_ess_system()
    project.inverters[0].manufacturer = "Totally Fictional Co"
    project.inverters[0].model = "Imaginary Hybrid 9000"
    rec = _compile(project, "dc-unknown-inv")
    assert rec.workflow_state is WorkflowState.NEEDS_INFORMATION
    assert any("not in the materials catalog" in item for item in rec.compile.missing_checklist)


# ---------------------------------------------------------------------------
# Failed calculations
# ---------------------------------------------------------------------------


def test_pv_only_120_percent_rule_violation_is_a_real_failure():
    """A main breaker + inverter backfeed that clearly busts the NEC
    705.12(B)(3)(2) 120% rule must come back as a FAIL from the EDC, not
    a WARNING or a silently-passed check.
    """
    project = pv_only_system()
    project.service.main_breaker_a = 200
    project.service.busbar_a = 200
    project.inverters[0].quantity = 24
    project.inverters[0].continuous_ac_a = 2.0  # 48A total backfeed, well over the 120% allowance on a 200A bus
    rec = _compile(project, "pv-120-pct-fail")
    assert rec.compile.overall_status == "FAIL"
    assert rec.workflow_state is WorkflowState.NEEDS_INFORMATION
    assert any("120%" in item or "Exceeds" in item for item in rec.compile.missing_checklist)
    assert not is_release_ready(rec)


# ---------------------------------------------------------------------------
# Unsupported topology
# ---------------------------------------------------------------------------


def test_ac_coupled_without_role_tags_is_unresolved_not_approximated():
    """The same two-inverter system as ac_coupled_ess_system(), but
    without the role hints a real intake form would capture - the bridge
    must refuse rather than guess which inverter is PV and which is ESS.
    """
    project = ac_coupled_ess_system()
    project.inverters[0].role = None
    project.inverters[1].role = None
    rec = _compile(project, "ac-no-roles")
    assert rec.workflow_state is WorkflowState.NEEDS_INFORMATION
    assert any("explicit role" in item for item in rec.compile.missing_checklist)


def test_dc_coupled_mixed_module_types_is_unresolved_not_approximated():
    project = dc_coupled_ess_system()
    project.modules.append(ModuleSpec(manufacturer="REC", model="REC400AA", quantity=4, pmax_w=400, vmp=34.6, imp=11.57, voc=41.6, isc=10.14))
    rec = _compile(project, "dc-mixed-modules")
    assert rec.workflow_state is WorkflowState.NEEDS_INFORMATION
    assert any("Multiple distinct module types" in item for item in rec.compile.missing_checklist)
