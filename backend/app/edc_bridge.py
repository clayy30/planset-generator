"""Bridge: this planset's ProjectInput -> Electrical Design Compiler (EDC)
ProjectInputForm.

This is the reverse direction of edm_bridge.py. The EDC owns electrical
topology, NEC validation, and the authoritative calculations (690.7/690.8/
705.12); this planset tool owns intake, roof/structural geometry, pricing-
adjacent BOM assembly, and document rendering. Before any generation
endpoint produces a release-grade packet, the stored project must be
compiled through the EDC and the result merged back in (see workflow.py) -
this module builds the EDC-side request for that round trip.

Like edm_bridge.py, this never approximates a case the target schema can't
represent: unsupported configurations raise EdcBridgeError naming exactly
what's unsupported, rather than silently collapsing multiple inverters to
one, picking an arbitrary module type, or guessing an inverter's topology
from its name.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .materials_catalog import INVERTERS
from .models import ProjectInput

# EDC's InverterType enum values (app/models/enums.py in pv-electrical-design-engine)
_CATALOG_TOPOLOGY_TO_EDC_TYPE = {
    "string": "string",
    "string_optimizer": "power_optimizer",
    "micro": "microinverter",
    "hybrid": "hybrid",
}

_PHASE_LABEL_TO_EDC = {
    "1\u00d8 3W": "single_phase",
    "1\u00d8": "single_phase",
    "3\u00d8 4W": "three_phase",
    "3\u00d8": "three_phase",
}


class EdcBridgeError(ValueError):
    """Raised when this project cannot be mapped into the EDC's schema
    without approximating something the EDC (or this bridge) doesn't yet
    support. The caller must treat this as "explicitly unresolved", not
    retry with a guess.
    """


def _parse_phase(phase_label: str) -> Optional[str]:
    if phase_label in _PHASE_LABEL_TO_EDC:
        return _PHASE_LABEL_TO_EDC[phase_label]
    if phase_label.startswith("1"):
        return "single_phase"
    if phase_label.startswith("3"):
        return "three_phase"
    return None


def _parse_service_voltage(voltage_label: str) -> Optional[float]:
    """"120/240V" -> 240.0, "208V" -> 208.0, "120/208V" -> 208.0 - the
    highest number in the label, which is the line-to-line/line voltage
    the EDC's single service_voltage field is meant to carry.
    """
    numbers = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", voltage_label)]
    return max(numbers) if numbers else None


def _parse_nec_edition(governing_codes: list[str]) -> Optional[str]:
    for code in governing_codes:
        if "National Electrical Code" in code or " NEC" in code or code.strip().endswith("NEC"):
            years = sorted(set(re.findall(r"\b(?:19|20)\d{2}\b", code)))
            if len(years) == 1:
                return years[0]
            # Two or more years in the same line (e.g. "2020 / 2023 National
            # Electrical Code (NEC) as adopted by AHJ") means the edition is
            # explicitly pending AHJ confirmation in the source text itself -
            # picking either one would silently resolve a genuine unknown.
            return None
    return None


def _strict_find_inverter(manufacturer: str, model: str) -> Optional[dict[str, Any]]:
    """Exact manufacturer match, plus a model match that's either exact or
    a whole-string containment in either direction (so "FlexBoss21 /
    IV-16000-HYB-AW" still matches the catalog's "FlexBoss21") - but never
    materials_catalog's own find_inverter(), whose fuzzy keyword scoring
    is tuned for UI autocomplete suggestions and will match a fabricated
    product name against a real catalog entry on nothing more than an
    incidental shared word across *different* manufacturers (e.g.
    "Imaginary Micro 9000" fuzzy-matching Enphase's microinverter on the
    keyword "micro"). This bridge needs to know the manufacturer/model it
    was given is a real, verified product - a loose match here would
    silently substitute the wrong equipment's electrical specs.
    """
    mfr = manufacturer.strip().lower()
    mdl = model.strip().lower()
    candidates = [it for it in INVERTERS if it.get("manufacturer", "").strip().lower() == mfr]
    for item in candidates:
        if item.get("model", "").strip().lower() == mdl:
            return item
    for item in candidates:
        item_mdl = item.get("model", "").strip().lower()
        if item_mdl and (item_mdl in mdl or mdl in item_mdl):
            return item
    return None


def _inverter_edc_type_and_max_voc(manufacturer: str, model: str, catalog_max_voc: float | None) -> tuple[Optional[str], Optional[float]]:
    hit = _strict_find_inverter(manufacturer, model)
    if not hit:
        return None, catalog_max_voc
    edc_type = _CATALOG_TOPOLOGY_TO_EDC_TYPE.get(hit.get("topology", ""))
    max_voc = catalog_max_voc if catalog_max_voc is not None else hit.get("max_voc")
    return edc_type, max_voc


def project_input_to_edc_form(project: ProjectInput, project_id: str) -> tuple[dict[str, Any], list[str]]:
    """Returns (edc_form, bridge_notes).

    edc_form is a dict matching the EDC's ProjectInputForm JSON schema
    (project / electrical_service / pv_system / battery_energy_storage /
    interconnection). Raises EdcBridgeError if this project's topology
    isn't representable by the EDC yet.

    bridge_notes are human-readable caveats about the mapping itself (not
    EDC validation findings) that the caller should surface to the
    reviewer - e.g. when a value had to be carried through from a field
    this tool uses for its own internal defaults, and its provenance (real
    site data vs. an inherited default) can't be verified at this layer.
    """
    unsupported: list[str] = []
    bridge_notes: list[str] = []

    # ---- modules: the EDC represents exactly one module type ----
    distinct_modules = {(m.manufacturer, m.model) for m in project.modules if m.quantity}
    if len(distinct_modules) > 1:
        unsupported.append(
            f"Multiple distinct module types ({', '.join(f'{mfr} {mdl}' for mfr, mdl in sorted(distinct_modules))}) "
            "are present, but the EDC represents exactly one module type per design. Split this into separate "
            "EDC-compiled sub-designs, or wait for multi-array support."
        )
    module = next((m for m in project.modules if m.quantity), None)

    # ---- inverters: the EDC represents one PV inverter, optionally plus
    # one distinct AC-coupled ESS inverter/gateway. Same model, multiple
    # units, is always fine (inverter_quantity). Two distinct models are
    # only representable when both are given an explicit role ('pv' /
    # 'ess') - there is no way to infer which physical unit is which from
    # manufacturer/model text alone, and guessing wrong would silently
    # misrepresent the topology.
    active_inverters = [i for i in project.inverters if i.quantity]
    distinct_inverters = {(i.manufacturer, i.model) for i in active_inverters}
    pv_inverter: Optional[Any] = None
    ess_inverter: Optional[Any] = None

    if len(distinct_inverters) == 0:
        pass
    elif len(distinct_inverters) == 1:
        pv_inverter = active_inverters[0]
    elif len(distinct_inverters) == 2:
        roles = {i.role for i in active_inverters}
        by_role = {i.role: i for i in active_inverters}
        if roles == {"pv", "ess"}:
            pv_inverter = by_role["pv"]
            ess_inverter = by_role["ess"]
        else:
            unsupported.append(
                f"Two distinct inverter models ({', '.join(f'{mfr} {mdl}' for mfr, mdl in sorted(distinct_inverters))}) "
                "are present without both being given an explicit role ('pv' and 'ess') - which one is the PV "
                "inverter and which is the AC-coupled ESS inverter/gateway can't be inferred from manufacturer/model "
                "text. Set InverterSpec.role on each, or combine them if this is actually one hybrid unit."
            )
    else:
        unsupported.append(
            f"{len(distinct_inverters)} distinct inverter models are present, but the EDC represents at most "
            "two (one PV inverter, one AC-coupled ESS inverter). Split this into separate EDC-compiled "
            "sub-designs, or wait for broader multi-inverter support."
        )

    inverter_edc_type = None
    inverter_max_voc = None
    if pv_inverter is not None:
        inverter_edc_type, inverter_max_voc = _inverter_edc_type_and_max_voc(
            pv_inverter.manufacturer, pv_inverter.model, pv_inverter.max_voc
        )
        if inverter_edc_type is None:
            unsupported.append(
                f"'{pv_inverter.manufacturer} {pv_inverter.model}' is not in the materials catalog, so its inverter "
                "topology (string / microinverter / hybrid / power optimizer) cannot be determined without "
                "guessing. Add it to materials_catalog.py with a 'topology' value, or correct the manufacturer/model."
            )

    if ess_inverter is not None:
        ess_edc_type, _ = _inverter_edc_type_and_max_voc(ess_inverter.manufacturer, ess_inverter.model, ess_inverter.max_voc)
        if ess_edc_type is None:
            unsupported.append(
                f"ESS inverter/gateway '{ess_inverter.manufacturer} {ess_inverter.model}' is not in the materials "
                "catalog - cannot confirm it's a real, verified product rather than a typo."
            )

    if unsupported:
        raise EdcBridgeError("Cannot compile through the EDC:\n- " + "\n- ".join(unsupported))

    inverter = pv_inverter

    # ---- stringing: uniform vs. heterogeneous (string_groups) ----
    modules_per_string = None
    number_of_strings = None
    string_groups: list[dict[str, Any]] = []
    if project.strings:
        series_counts = {s.modules_in_series for s in project.strings}
        if len(series_counts) == 1:
            modules_per_string = project.strings[0].modules_in_series
            number_of_strings = sum(s.parallel_strings for s in project.strings)
        else:
            # Heterogeneous stringing / multiple MPPTs with different series
            # counts - the EDC's string_groups field models this explicitly
            # instead of forcing a lossy single average.
            string_groups = [
                {
                    "name": s.name,
                    "modules_in_series": s.modules_in_series,
                    "parallel_strings": s.parallel_strings,
                    "mppt_index": s.mppt_index,
                }
                for s in project.strings
            ]

    from .models import AmbientDesign

    ambient_low = project.ambient.record_low_c
    if ambient_low == AmbientDesign().record_low_c:
        bridge_notes.append(
            f"ambient.record_low_c is exactly this tool's default ({AmbientDesign().record_low_c}\u00b0C) - "
            "confirm this reflects the actual site's ASHRAE/record-low design temperature and isn't an "
            "unconfirmed inherited default before relying on the NEC 690.7 cold-Voc result."
        )

    pv_system: dict[str, Any] = {
        "module_manufacturer": module.manufacturer if module else None,
        "module_model": module.model if module else None,
        "module_quantity": sum(m.quantity for m in project.modules) if module else None,
        "module_wattage": module.pmax_w if module else None,
        "module_Voc": module.voc if module else None,
        "module_Isc": module.isc if module else None,
        "module_Vmp": module.vmp if module else None,
        "module_Imp": module.imp if module else None,
        "module_voc_temp_coefficient_pct_per_c": module.voc_temp_coeff_pct_per_c if module else None,
        "modules_per_string": modules_per_string,
        "number_of_strings": number_of_strings,
        "string_groups": string_groups,
        "ambient_design_low_temp_c": project.ambient.record_low_c,
        "inverter_manufacturer": inverter.manufacturer if inverter else None,
        "inverter_model": inverter.model if inverter else None,
        "inverter_quantity": inverter.quantity if inverter else None,
        "inverter_type": inverter_edc_type,
        # The EDC's AC_output_rating is the TOTAL AC output current across
        # all units of this inverter model (used directly in the 705.12
        # breaker/busbar calculation) - not a per-unit figure.
        "AC_output_rating": (inverter.continuous_ac_a * inverter.quantity) if inverter else None,
        "DC_capacity": (sum(m.quantity * m.pmax_w for m in project.modules) / 1000.0) if project.modules else None,
        "inverter_max_dc_voltage": inverter_max_voc,
    }

    has_battery = any(b.quantity for b in project.batteries)
    battery = next((b for b in project.batteries if b.quantity), None)
    battery_energy_storage = {
        "ESS_installed": has_battery,
        "manufacturer": battery.manufacturer if battery else None,
        "model": battery.model if battery else None,
        "quantity": battery.quantity if battery else None,
        "voltage": battery.nominal_v if battery else None,
        "capacity": battery.usable_kwh if battery else None,
        # The EDC has no equivalent of these yet - never guessed:
        "chemistry": None,
        "location": None,
        "indoor_outdoor": None,
        "backup_configuration": _backup_mode_to_edc(project.service.backup_mode.value),
        "ess_inverter_manufacturer": ess_inverter.manufacturer if ess_inverter else None,
        "ess_inverter_model": ess_inverter.model if ess_inverter else None,
    }

    interconnection_method, load_side, supply_side = _interconnection_to_edc(project.service.interconnection.value)

    electrical_service = {
        "service_voltage": _parse_service_voltage(project.service.voltage),
        "phase": _parse_phase(project.service.phase),
        "frequency": 60.0,
        "service_rating": float(project.service.service_a),
        "busbar_rating": float(project.service.busbar_a) if project.service.busbar_a is not None else None,
        "main_breaker_rating": float(project.service.main_breaker_a),
        "meter_configuration": "production meter" if project.service.production_meter else None,
        "panel_configuration": None,
        "num_disconnects": project.service.num_disconnects,
    }

    project_block = {
        "project_id": project_id,
        "location": project.meta.address.line1 or None,
        "state": project.meta.address.state or None,
        "county": project.meta.address.county or None,
        "municipality": project.meta.address.city or None,
        "AHJ": project.meta.ahj or None,
        "utility_provider": project.meta.utility or None,
        "NEC_edition": _parse_nec_edition(project.meta.governing_codes),
    }

    edc_form = {
        "project": project_block,
        "electrical_service": electrical_service,
        "pv_system": pv_system,
        "battery_energy_storage": battery_energy_storage,
        "interconnection": {
            "interconnection_method": interconnection_method,
            "load_side": load_side,
            "supply_side": supply_side,
            # Not auto-confirmed: NEC 705.12(B)(2)(3)(c) requires the breaker be
            # dedicated and marked, but whether that's actually true in the field
            # is a verification step for the engineering reviewer, not something
            # this bridge can infer from interconnection_method alone.
            "dedicated_breaker": None,
            "export_limit": project.service.export_limit_a,
            "utility_requirements": None,
        },
    }
    return edc_form, bridge_notes


_BACKUP_MODE_TO_EDC = {
    "none": "none",
    "whole_panel": "whole_home",
    "half_home": "partial_home",
    "critical_loads": "critical_loads_panel",
    "full_dual_disco": "partial_home",  # closest EDC concept; num_disconnects carries the rest
}


def _backup_mode_to_edc(backup_mode: str) -> Optional[str]:
    return _BACKUP_MODE_TO_EDC.get(backup_mode)


_INTERCONNECTION_TO_EDC = {
    "backfeed_breaker": ("load_side", True, False),
    "load_side_hybrid": ("load_side", True, False),
    "dual_disco_hybrid": ("load_side", True, False),
    "supply_side_tap": ("supply_side", False, True),
    "feeder_tap": ("supply_side", False, True),
    "gridboss_mid": (None, None, None),  # genuinely not representable yet - left unresolved
}


def _interconnection_to_edc(method: str) -> tuple[Optional[str], Optional[bool], Optional[bool]]:
    return _INTERCONNECTION_TO_EDC.get(method, (None, None, None))
