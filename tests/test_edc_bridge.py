"""Tests for edc_bridge.py - the ProjectInput -> EDC ProjectInputForm
adapter (the reverse direction of edm_bridge.py).

The EDC owns electrical topology/validation; this bridge's job is to hand
it a faithful request and to refuse - loudly, by name - whenever this
project's configuration isn't representable in the EDC's schema, rather
than silently collapsing or guessing.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.edc_bridge import EdcBridgeError, project_input_to_edc_form  # noqa: E402
from backend.app.models import AmbientDesign, InverterSpec, ModuleSpec, StringDesign  # noqa: E402
from backend.app.presets import duracell_400a_half_home, eg4_gridboss_sample  # noqa: E402


def test_duracell_hybrid_maps_cleanly():
    project = duracell_400a_half_home()
    form, notes = project_input_to_edc_form(project, "duracell-1")

    assert form["project"]["project_id"] == "duracell-1"
    assert form["project"]["AHJ"] == "Effingham County"
    assert form["pv_system"]["module_manufacturer"] == "Canadian Solar"
    assert form["pv_system"]["module_quantity"] == 24
    assert form["pv_system"]["inverter_type"] == "hybrid"
    # Catalog max_voc (500V) carried through as the EDC's inverter_max_dc_voltage.
    assert form["pv_system"]["inverter_max_dc_voltage"] == 500.0
    # AC_output_rating is the EDC's TOTAL figure: continuous_ac_a * quantity.
    assert form["pv_system"]["AC_output_rating"] == pytest.approx(62.5 * 1)
    assert form["electrical_service"]["busbar_rating"] == 400.0
    assert form["electrical_service"]["num_disconnects"] == 2
    assert form["battery_energy_storage"]["ESS_installed"] is True
    assert form["battery_energy_storage"]["backup_configuration"] == "partial_home"
    assert form["interconnection"]["interconnection_method"] == "load_side"


def test_gridboss_interconnection_left_unresolved_not_guessed():
    """gridboss_mid has no EDC equivalent - it must come through as None,
    not be forced into load_side or supply_side.
    """
    project = eg4_gridboss_sample()
    form, notes = project_input_to_edc_form(project, "eg4-1")
    assert form["interconnection"]["interconnection_method"] is None
    assert form["interconnection"]["load_side"] is None
    assert form["interconnection"]["supply_side"] is None


def test_ambiguous_nec_edition_not_silently_resolved():
    """ProjectMeta's default governing_codes line reads '2020 / 2023
    National Electrical Code (NEC) as adopted by AHJ' - two candidate
    years. Picking either would silently resolve a genuine unknown.
    """
    project = duracell_400a_half_home()
    form, notes = project_input_to_edc_form(project, "nec-edition-1")
    assert form["project"]["NEC_edition"] is None


def test_default_ambient_low_temp_flagged_as_a_bridge_note():
    project = duracell_400a_half_home()
    assert project.ambient.record_low_c == AmbientDesign().record_low_c  # preset never overrides it
    form, notes = project_input_to_edc_form(project, "ambient-1")
    assert form["pv_system"]["ambient_design_low_temp_c"] == AmbientDesign().record_low_c
    assert any("record_low_c" in n and "default" in n for n in notes)


def test_two_inverters_without_roles_unsupported():
    project = duracell_400a_half_home()
    project.inverters.append(
        InverterSpec(manufacturer="SolarEdge", model="SE7600H", quantity=1, continuous_ac_w=7600, continuous_ac_a=31.7)
    )
    with pytest.raises(EdcBridgeError, match="explicit role"):
        project_input_to_edc_form(project, "multi-inv-1")


def test_two_inverters_with_pv_and_ess_roles_both_map_through():
    project = duracell_400a_half_home()
    project.inverters[0].role = "pv"
    project.inverters.append(
        InverterSpec(
            manufacturer="SolarEdge",
            model="SE7600H",
            quantity=1,
            continuous_ac_w=7600,
            continuous_ac_a=31.7,
            role="ess",
        )
    )
    form, notes = project_input_to_edc_form(project, "ac-coupled-roles-1")
    assert form["pv_system"]["inverter_manufacturer"] == "Duracell Power Center"
    assert form["battery_energy_storage"]["ess_inverter_manufacturer"] == "SolarEdge"
    assert form["battery_energy_storage"]["ess_inverter_model"] == "SE7600H"


def test_multiple_distinct_module_types_unsupported():
    project = duracell_400a_half_home()
    project.modules.append(
        ModuleSpec(manufacturer="REC", model="REC400AA", quantity=6, pmax_w=400, vmp=34.6, imp=11.57, voc=41.6, isc=10.14)
    )
    with pytest.raises(EdcBridgeError, match="Multiple distinct module types"):
        project_input_to_edc_form(project, "multi-mod-1")


def test_inverter_not_in_catalog_unsupported_not_guessed():
    project = duracell_400a_half_home()
    project.inverters[0].manufacturer = "UnknownBrand"
    project.inverters[0].model = "Totally Fictional Model 9000"
    with pytest.raises(EdcBridgeError, match="not in the materials catalog"):
        project_input_to_edc_form(project, "unknown-inv-1")


def test_multiple_module_and_inverter_problems_reported_together():
    """Both gaps must surface in one error, not just the first encountered."""
    project = duracell_400a_half_home()
    project.inverters.append(
        InverterSpec(manufacturer="SolarEdge", model="SE7600H", quantity=1, continuous_ac_w=7600, continuous_ac_a=31.7)
    )
    project.modules.append(
        ModuleSpec(manufacturer="REC", model="REC400AA", quantity=6, pmax_w=400, vmp=34.6, imp=11.57, voc=41.6, isc=10.14)
    )
    with pytest.raises(EdcBridgeError) as exc_info:
        project_input_to_edc_form(project, "multi-both-1")
    message = str(exc_info.value)
    assert "explicit role" in message
    assert "Multiple distinct module types" in message


def test_heterogeneous_stringing_maps_to_string_groups():
    project = duracell_400a_half_home()
    project.strings = [
        StringDesign(name="MPPT1", module_model="CS6.1-54TM-H-450", modules_in_series=8, parallel_strings=1, mppt_index=1),
        StringDesign(name="MPPT2", module_model="CS6.1-54TM-H-450", modules_in_series=10, parallel_strings=1, mppt_index=2),
    ]
    form, notes = project_input_to_edc_form(project, "hetero-1")
    assert form["pv_system"]["modules_per_string"] is None
    assert form["pv_system"]["number_of_strings"] is None
    assert len(form["pv_system"]["string_groups"]) == 2
    series = {g["modules_in_series"] for g in form["pv_system"]["string_groups"]}
    assert series == {8, 10}


def test_uniform_stringing_maps_to_single_values_not_string_groups():
    project = duracell_400a_half_home()  # 3 strings, all 8-in-series
    form, notes = project_input_to_edc_form(project, "uniform-1")
    assert form["pv_system"]["modules_per_string"] == 8
    assert form["pv_system"]["number_of_strings"] == 3
    assert form["pv_system"]["string_groups"] == []


def test_no_inverters_or_modules_flows_through_as_blank_not_unsupported():
    """An incomplete project (nothing entered yet) must not be refused by
    this bridge - that's the EDC's own ENGINEERING_INPUT_REQUIRED job, not
    a bridge-level error.
    """
    project = duracell_400a_half_home()
    project.inverters = []
    project.modules = []
    form, notes = project_input_to_edc_form(project, "empty-1")
    assert form["pv_system"]["inverter_manufacturer"] is None
    assert form["pv_system"]["module_manufacturer"] is None
