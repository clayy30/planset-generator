"""Tests for edm_bridge.py - the EDC export -> ProjectInput adapter.

Unlike lumen_bridge (sales data, OK to default), this bridge must never
guess required engineering data the EDC itself left blank. Most of these
tests are about proving that refusal, not just the happy path.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.calcs import compute_system  # noqa: E402
from backend.app.edm_bridge import EdmImportError, edm_bundle_to_project_input  # noqa: E402
from backend.app.models import BackupMode, InterconnectionMethod  # noqa: E402
from backend.app.render import render_planset_html  # noqa: E402


def _pv_only_bundle() -> dict:
    return {
        "schema_version.json": {"schema_version": "edm/v0"},
        "project.json": {
            "project": {
                "project_id": "pv-only-1",
                "location": "123 Main St, Atlanta, GA",
                "state": "GA",
                "county": "Fulton",
                "municipality": "Atlanta",
                "AHJ": "City of Atlanta",
                "utility_provider": "Georgia Power",
                "NEC_edition": "2023",
            },
            "electrical_service": {
                "service_voltage": 240,
                "phase": "single_phase",
                "frequency": 60,
                "service_rating": 200,
                "busbar_rating": 200,
                "main_breaker_rating": 175,
                "meter_configuration": "net metering",
                "panel_configuration": "200A main panel",
            },
            "pv_system": {
                "module_manufacturer": "Qcells",
                "module_model": "Q.PEAK DUO BLK ML-G10+",
                "module_quantity": 20,
                "module_wattage": 400,
                "module_Voc": 41.4,
                "module_Isc": 10.5,
                "module_Vmp": 34.6,
                "module_Imp": 10.0,
                "module_voc_temp_coefficient_pct_per_c": -0.29,
                "modules_per_string": 10,
                "number_of_strings": 2,
                "ambient_design_low_temp_c": -5.0,
                "inverter_manufacturer": "Enphase",
                "inverter_model": "IQ8",
                "inverter_quantity": 20,
                "inverter_type": "microinverter",
                "AC_output_rating": 32,
                "DC_capacity": 8,
            },
            "battery_energy_storage": {"ESS_installed": False},
            "interconnection": {
                "interconnection_method": "load_side",
                "load_side": True,
                "supply_side": False,
                "dedicated_breaker": True,
                "export_limit": None,
                "utility_requirements": "Georgia Power Rider IS",
            },
        },
        "equipment.json": [],
        "connections.json": [],
        "calculations.json": [
            {
                "calculation_id": "busbar_120_percent_rule",
                "description": "120% rule",
                "result": 215.0,
                "unit": "A",
                "formula": "x",
                "code_reference": "NEC 705.12(B)(3)(2)",
                "inputs_used": {
                    "busbar_rating": 200,
                    "main_breaker_rating": 175,
                    "inverter_ac_output_rating": 32,
                    "backfeed_breaker_min": 40.0,
                    "allowed": 240.0,
                },
            },
        ],
        "validation.json": {
            "overall_status": "WARNING",
            "results": [
                {
                    "status": "WARNING",
                    "rule_id": "nec_690",
                    "code_reference": "NEC 690.13/690.15",
                    "message": "No standalone DC disconnect was modeled.",
                    "affected_object_id": None,
                    "missing_input": None,
                },
            ],
        },
        "labels.json": [],
        "schedules.json": {"equipment_schedule": [], "disconnect_schedule": [], "conductor_schedule": []},
        "topology.json": {
            "architecture": "pv_only",
            "architecture_rationale": "battery_energy_storage.ESS_installed is False",
            "node_sequence": [],
            "unresolved": [],
        },
    }


def _ac_coupled_ess_bundle() -> dict:
    bundle = _pv_only_bundle()
    bundle["project.json"]["project"]["project_id"] = "ac-coupled-1"
    bundle["project.json"]["pv_system"]["inverter_type"] = "string"
    bundle["project.json"]["battery_energy_storage"] = {
        "ESS_installed": True,
        "manufacturer": "Generac",
        "model": "PWRcell",
        "quantity": 1,
        "chemistry": "LFP",
        "voltage": 48,
        "capacity": 17.1,
        "location": "Garage exterior wall",
        "indoor_outdoor": "outdoor",
        "backup_configuration": "partial_home",
        "ess_inverter_manufacturer": "Generac",
        "ess_inverter_model": "PWRcell Inverter",
    }
    bundle["topology.json"] = {
        "architecture": "ac_coupled_ess",
        "architecture_rationale": "distinct AC-coupled ESS inverter specified",
        "node_sequence": [],
        "unresolved": [],
    }
    bundle["calculations.json"] = []  # no busbar calc this time - exercise the AC_output_rating fallback
    return bundle


def test_pv_only_bundle_builds_expected_project():
    project = edm_bundle_to_project_input(_pv_only_bundle())

    assert len(project.modules) == 1
    mod = project.modules[0]
    assert mod.manufacturer == "Qcells"
    assert mod.quantity == 20
    assert mod.voc == 41.4

    assert len(project.inverters) == 1
    inv = project.inverters[0]
    assert inv.manufacturer == "Enphase"
    assert inv.continuous_ac_a == 32.0
    assert inv.continuous_ac_w == 32.0 * 240.0

    assert project.batteries == []
    assert project.service.interconnection is InterconnectionMethod.BACKFEED
    assert project.service.backup_mode is BackupMode.NONE
    # Uses the EDC's own already-computed value, not a re-derived one.
    assert project.service.backfeed_breaker_a == 40

    assert len(project.strings) == 1
    assert project.strings[0].modules_in_series == 10
    assert project.strings[0].parallel_strings == 2


def test_ac_coupled_ess_bundle_builds_battery_and_backup_mode():
    project = edm_bundle_to_project_input(_ac_coupled_ess_bundle())

    assert len(project.batteries) == 1
    bat = project.batteries[0]
    assert bat.manufacturer == "Generac"
    assert bat.usable_kwh == 17.1

    assert project.service.interconnection is InterconnectionMethod.LOAD_SIDE_HYBRID
    assert project.service.backup_mode is BackupMode.HALF_HOME
    # ESS_installed systems don't use backfeed_breaker_a at all.
    assert project.service.backfeed_breaker_a is None


def test_backfeed_breaker_a_falls_back_to_formula_without_busbar_calc():
    bundle = _pv_only_bundle()
    bundle["calculations.json"] = []  # EDC didn't produce the 120% calc entry
    project = edm_bundle_to_project_input(bundle)
    # 32A * 1.25 = 40A, rounded up to nearest 5A = 40A
    assert project.service.backfeed_breaker_a == 40


def test_missing_required_fields_reports_all_gaps_in_one_pass():
    bundle = {
        "schema_version.json": {"schema_version": "edm/v0"},
        "project.json": {
            "project": {"project_id": "p1"},
            "electrical_service": {},
            "pv_system": {"module_manufacturer": "Qcells"},
            "battery_energy_storage": {"ESS_installed": True, "manufacturer": None, "model": None},
            "interconnection": {},
        },
        "equipment.json": [],
        "connections.json": [],
        "calculations.json": [],
        "validation.json": {"overall_status": "ENGINEERING_INPUT_REQUIRED", "results": []},
        "labels.json": [],
        "schedules.json": {},
        "topology.json": {
            "architecture": "ac_coupled_ess",
            "architecture_rationale": "x",
            "node_sequence": [],
            "unresolved": [],
        },
    }

    with pytest.raises(EdmImportError) as exc_info:
        edm_bundle_to_project_input(bundle)

    message = str(exc_info.value)
    # Module, inverter, AND battery gaps must all be reported together -
    # not just the first category encountered.
    assert "pv_system.module_quantity" in message
    assert "pv_system.inverter_manufacturer" in message
    assert "battery_energy_storage.manufacturer" in message


def test_unresolved_architecture_raises_with_reason():
    bundle = _pv_only_bundle()
    bundle["topology.json"] = {
        "architecture": None,
        "architecture_rationale": "x",
        "node_sequence": [],
        "unresolved": [{"missing_item": "pv_system.inverter_type", "why_it_matters": "x"}],
    }
    with pytest.raises(EdmImportError, match="pv_system.inverter_type"):
        edm_bundle_to_project_input(bundle)


def test_unsupported_schema_version_raises():
    bundle = _pv_only_bundle()
    bundle["schema_version.json"] = {"schema_version": "edm/v99"}
    with pytest.raises(EdmImportError, match="Unsupported EDM schema_version"):
        edm_bundle_to_project_input(bundle)


def test_missing_bundle_file_raises():
    bundle = _pv_only_bundle()
    del bundle["calculations.json"]
    with pytest.raises(EdmImportError, match="calculations.json"):
        edm_bundle_to_project_input(bundle)


def test_validation_findings_propagate_into_electrical_notes():
    project = edm_bundle_to_project_input(_pv_only_bundle())
    joined = " ".join(project.notes_electrical)
    assert "WARNING" in joined
    assert "No standalone DC disconnect was modeled." in joined


def test_customer_name_defaults_to_explicit_placeholder_not_silently_invented():
    project = edm_bundle_to_project_input(_pv_only_bundle())
    assert "not captured by EDC" in project.meta.customer_name
    assert project.meta.company == ""
    assert project.meta.designer == ""


def test_customer_name_override_is_honored():
    project = edm_bundle_to_project_input(
        _pv_only_bundle(), customer_name="Jane Homeowner", company="Savannah Solar Power", designer="J. Designer"
    )
    assert project.meta.customer_name == "Jane Homeowner"
    assert project.meta.company == "Savannah Solar Power"
    assert project.meta.designer == "J. Designer"


def test_pv_only_bundle_renders_full_planset():
    project = edm_bundle_to_project_input(_pv_only_bundle())
    html = render_planset_html(project, project_id="test-edm-pv-only", build_spec_appendix=False)
    assert "<html" in html.lower()
    assert 'class="schemdraw-sld"' in html


def test_ac_coupled_ess_bundle_renders_full_planset():
    project = edm_bundle_to_project_input(_ac_coupled_ess_bundle())
    html = render_planset_html(project, project_id="test-edm-ac-coupled", build_spec_appendix=False)
    assert "<html" in html.lower()
    assert 'class="schemdraw-sld"' in html


def test_compute_system_runs_without_error_on_bridged_project():
    project = edm_bundle_to_project_input(_pv_only_bundle())
    totals = compute_system(project)
    assert totals.module_count == 20
    assert totals.dc_kw == pytest.approx(8.0)
