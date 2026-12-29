"""Bridge: Electrical Design Compiler (EDC) export -> Planset Generator ProjectInput.

The EDC (github.com/clayy30/pv-electrical-design-engine) is the engineering
intelligence layer upstream of this planset generator: given structured
project input, it decides electrical architecture, builds an equipment
graph, runs NEC/AHJ validation against it, and exports a validated
Electrical Design Model (EDM) via `GET /engineering-model/{project_id}` -
a 9-key JSON bundle: schema_version.json, project.json, equipment.json,
topology.json, connections.json, calculations.json, validation.json,
labels.json, schedules.json.

This is deliberately NOT structured like lumen_bridge.py. lumen_bridge
imports a sales proposal, where filling gaps with reasonable defaults is
appropriate for a preliminary design a human will finalize anyway. The
EDM is different: it is data the EDC has already decided it either knows
or doesn't, and it says so explicitly (an absent required field, or an
ENGINEERING_INPUT_REQUIRED entry in validation.json, means the EDC itself
refused to guess). This bridge honors that: wherever a planset field has
no safe default and the EDM left it blank, this bridge raises
EdmImportError naming exactly what's missing, rather than inventing a
module Voc or an inverter rating out of nothing.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Optional

from .models import (
    Address,
    AmbientDesign,
    ArrayLayout,
    BackupMode,
    BatterySpec,
    DesignCriteria,
    InterconnectionMethod,
    InverterSpec,
    ModuleSpec,
    ProjectInput,
    ProjectMeta,
    ServiceSpec,
    StringDesign,
)

SUPPORTED_SCHEMA_VERSIONS = {"edm/v0"}

_BACKUP_MODE_MAP = {
    "none": BackupMode.NONE,
    "whole_home": BackupMode.WHOLE_PANEL,
    "partial_home": BackupMode.HALF_HOME,
    "critical_loads_panel": BackupMode.CRITICAL_LOADS,
}

# The EDC only distinguishes single_phase / three_phase, not wire count.
# These map to the most common US residential/commercial convention for
# each - a documented formatting convention, not a data guess.
_PHASE_LABEL = {
    "single_phase": "1\u00d8 3W",
    "three_phase": "3\u00d8 4W",
}
_PHASE_VOLTAGE_FORMAT = {
    "single_phase": lambda v: f"120/{int(v)}V",
    "three_phase": lambda v: f"{int(v)}V",
}

BACKFEED_ROUND_TO_A = 5
CONTINUOUS_CURRENT_FACTOR = 1.25  # NEC 690.8(A)(1) / 705.12, same constant the EDC itself uses


class EdmImportError(ValueError):
    """Raised when an EDM export cannot be imported without guessing."""


def _bundle_part(bundle: dict[str, Any], filename: str) -> Any:
    if filename not in bundle:
        raise EdmImportError(
            f"EDM export bundle is missing '{filename}'. Expected the 9-file bundle returned by "
            "GET /engineering-model/{project_id}."
        )
    return bundle[filename]


def edm_bundle_to_project_input(
    bundle: dict[str, Any],
    *,
    customer_name: Optional[str] = None,
    company: Optional[str] = None,
    designer: Optional[str] = None,
) -> ProjectInput:
    """Converts an EDC export bundle into a planset ProjectInput.

    `customer_name` / `company` / `designer` are accepted as optional
    overrides because the EDC's Input Layer has no concept of customer
    identity or design-firm attribution - it is an engineering schema, not
    a permit-document schema. When not supplied, these are left as an
    explicit "not captured by EDC" placeholder rather than silently
    inheriting an unrelated example value from this tool's own defaults.

    Raises EdmImportError if the EDM's architecture is unresolved, its
    schema_version is unsupported, or required engineering data (module
    nameplate specs, inverter identity/rating, or - when ESS_installed is
    true - battery identity) is missing.
    """
    schema_version = _bundle_part(bundle, "schema_version.json").get("schema_version")
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise EdmImportError(
            f"Unsupported EDM schema_version '{schema_version}'. This bridge supports: "
            f"{sorted(SUPPORTED_SCHEMA_VERSIONS)}."
        )

    pdata = _bundle_part(bundle, "project.json")
    topology = _bundle_part(bundle, "topology.json")
    validation = _bundle_part(bundle, "validation.json")
    calculations = {c["calculation_id"]: c for c in _bundle_part(bundle, "calculations.json")}

    architecture = topology.get("architecture")
    if architecture is None:
        unresolved = topology.get("unresolved") or []
        reasons = "; ".join(u.get("missing_item", "unknown") for u in unresolved) or "unknown reason"
        raise EdmImportError(
            f"EDM has no resolved architecture (topology.architecture is null): {reasons}. "
            "Cannot build a planset from an unresolved topology."
        )

    project = pdata.get("project") or {}
    svc = pdata.get("electrical_service") or {}
    pv = pdata.get("pv_system") or {}
    bess = pdata.get("battery_energy_storage") or {}
    ic = pdata.get("interconnection") or {}

    missing: list[str] = []
    modules = _build_modules(pv, missing)
    inverters = _build_inverters(pv, svc, missing)
    batteries = _build_batteries(bess, missing)
    if missing:
        raise EdmImportError(
            "EDM export is missing required engineering data the planset cannot be built "
            "without:\n- " + "\n- ".join(missing)
        )

    service = _build_service(svc, ic, architecture, pv, bess, calculations)
    strings = _build_strings(pv)

    module_quantity = pv.get("module_quantity") or sum(m.quantity for m in modules)
    array = ArrayLayout(modules_per_plane=[module_quantity], roof_planes=1)

    meta = _build_meta(project, pv, customer_name, company, designer)
    notes_construction, notes_electrical = _build_notes(project, topology, validation, architecture, ic)

    ess_installed = bool(bess.get("ESS_installed"))
    custom_title = "PHOTOVOLTAIC / HYBRID ENERGY STORAGE SYSTEM" if ess_installed else "PHOTOVOLTAIC SYSTEM"

    ambient_kwargs: dict[str, Any] = {}
    if pv.get("ambient_design_low_temp_c") is not None:
        ambient_kwargs["record_low_c"] = pv["ambient_design_low_temp_c"]

    return ProjectInput(
        custom_title=custom_title,
        meta=meta,
        criteria=DesignCriteria(),
        ambient=AmbientDesign(**ambient_kwargs),
        modules=modules,
        inverters=inverters,
        batteries=batteries,
        service=service,
        strings=strings,
        array=array,
        wires=[],
        critical_loads=[],
        notes_construction=notes_construction,
        notes_electrical=notes_electrical,
    )


def _build_modules(pv: dict[str, Any], missing: list[str]) -> list[ModuleSpec]:
    required = {
        "module_manufacturer": pv.get("module_manufacturer"),
        "module_model": pv.get("module_model"),
        "module_quantity": pv.get("module_quantity"),
        "module_wattage": pv.get("module_wattage"),
        "module_Voc": pv.get("module_Voc"),
        "module_Isc": pv.get("module_Isc"),
        "module_Vmp": pv.get("module_Vmp"),
        "module_Imp": pv.get("module_Imp"),
    }
    had_gap = False
    for field_name, value in required.items():
        if value is None:
            had_gap = True
            missing.append(
                f"pv_system.{field_name} - required to build a module schedule entry; the "
                "planset's module spec has no safe default for nameplate electrical data."
            )
    if had_gap:
        return []

    kwargs: dict[str, Any] = dict(
        manufacturer=pv["module_manufacturer"],
        model=pv["module_model"],
        quantity=int(pv["module_quantity"]),
        pmax_w=float(pv["module_wattage"]),
        vmp=float(pv["module_Vmp"]),
        imp=float(pv["module_Imp"]),
        voc=float(pv["module_Voc"]),
        isc=float(pv["module_Isc"]),
    )
    coeff = pv.get("module_voc_temp_coefficient_pct_per_c")
    if coeff is not None:
        kwargs["voc_temp_coeff_pct_per_c"] = float(coeff)
    return [ModuleSpec(**kwargs)]


def _build_inverters(pv: dict[str, Any], svc: dict[str, Any], missing: list[str]) -> list[InverterSpec]:
    required = {
        "inverter_manufacturer": pv.get("inverter_manufacturer"),
        "inverter_model": pv.get("inverter_model"),
        "AC_output_rating": pv.get("AC_output_rating"),
    }
    had_gap = False
    for field_name, value in required.items():
        if value is None:
            had_gap = True
            missing.append(f"pv_system.{field_name} - required to build the inverter schedule entry.")
    if had_gap:
        return []

    nominal_vac = svc.get("service_voltage") or 240
    cont_a = float(pv["AC_output_rating"])
    cont_w = cont_a * float(nominal_vac)

    return [
        InverterSpec(
            manufacturer=pv["inverter_manufacturer"],
            model=pv["inverter_model"],
            quantity=int(pv.get("inverter_quantity") or 1),
            continuous_ac_w=cont_w,
            continuous_ac_a=cont_a,
            max_ac_a=cont_a,
            nominal_vac=float(nominal_vac),
            # EDC has no inverter max_pv_w/max_voc/mppt/passthrough/battery_cont_w fields -
            # left at InverterSpec defaults rather than guessed.
        )
    ]


def _build_batteries(bess: dict[str, Any], missing: list[str]) -> list[BatterySpec]:
    if not bess.get("ESS_installed"):
        return []

    required = {
        "manufacturer": bess.get("manufacturer"),
        "model": bess.get("model"),
    }
    had_gap = False
    for field_name, value in required.items():
        if value is None:
            had_gap = True
            missing.append(
                f"battery_energy_storage.{field_name} - battery_energy_storage.ESS_installed is "
                "true, but the planset's battery spec requires a manufacturer and model."
            )
    if had_gap:
        return []

    kwargs: dict[str, Any] = dict(
        manufacturer=bess["manufacturer"],
        model=bess["model"],
        quantity=int(bess.get("quantity") or 1),
    )
    if bess.get("capacity") is not None:
        kwargs["usable_kwh"] = float(bess["capacity"])
    if bess.get("voltage") is not None:
        kwargs["nominal_v"] = float(bess["voltage"])
    return [BatterySpec(**kwargs)]


def _service_interconnection(ic: dict[str, Any], architecture: str) -> InterconnectionMethod:
    method = ic.get("interconnection_method")
    if method == "supply_side":
        return InterconnectionMethod.SUPPLY_SIDE_TAP
    if method == "load_side":
        if architecture == "pv_only":
            return InterconnectionMethod.BACKFEED
        return InterconnectionMethod.LOAD_SIDE_HYBRID
    raise EdmImportError(
        "interconnection.interconnection_method is not set on the EDM; cannot choose a planset "
        "interconnection method (backfeed / load-side hybrid / supply-side tap)."
    )


def _build_service(
    svc: dict[str, Any],
    ic: dict[str, Any],
    architecture: str,
    pv: dict[str, Any],
    bess: dict[str, Any],
    calculations: dict[str, Any],
) -> ServiceSpec:
    kwargs: dict[str, Any] = {"interconnection": _service_interconnection(ic, architecture)}

    voltage = svc.get("service_voltage")
    phase = svc.get("phase")
    if voltage is not None and phase in _PHASE_VOLTAGE_FORMAT:
        kwargs["voltage"] = _PHASE_VOLTAGE_FORMAT[phase](voltage)
    if phase in _PHASE_LABEL:
        kwargs["phase"] = _PHASE_LABEL[phase]

    if svc.get("service_rating") is not None:
        kwargs["service_a"] = int(svc["service_rating"])
    if svc.get("main_breaker_rating") is not None:
        kwargs["main_breaker_a"] = int(svc["main_breaker_rating"])
    if svc.get("busbar_rating") is not None:
        kwargs["busbar_a"] = int(svc["busbar_rating"])

    backup = bess.get("backup_configuration")
    if backup in _BACKUP_MODE_MAP:
        kwargs["backup_mode"] = _BACKUP_MODE_MAP[backup]

    if not bess.get("ESS_installed"):
        backfeed = _resolve_backfeed_min(pv, calculations)
        if backfeed is not None:
            kwargs["backfeed_breaker_a"] = max(15, int((backfeed + BACKFEED_ROUND_TO_A - 1) // BACKFEED_ROUND_TO_A * BACKFEED_ROUND_TO_A))

    meter_config = (svc.get("meter_configuration") or "").lower()
    if "production" in meter_config:
        kwargs["production_meter"] = True

    export_limit = ic.get("export_limit")
    if export_limit is not None:
        kwargs["export_limit_a"] = float(export_limit)

    return ServiceSpec(**kwargs)


def _resolve_backfeed_min(pv: dict[str, Any], calculations: dict[str, Any]) -> Optional[float]:
    """Prefers the EDC's own already-validated 120% rule calculation (so the
    two tools never report different numbers for the same design); falls
    back to the same NEC 690.8(A)(1)/705.12 formula the EDC itself uses,
    computed directly from AC_output_rating when that calculation entry
    didn't fire (e.g. busbar_rating wasn't supplied).
    """
    busbar_calc = calculations.get("busbar_120_percent_rule")
    if busbar_calc is not None:
        value = busbar_calc.get("inputs_used", {}).get("backfeed_breaker_min")
        if value is not None:
            return float(value)
    ac_rating = pv.get("AC_output_rating")
    if ac_rating is not None:
        return float(ac_rating) * CONTINUOUS_CURRENT_FACTOR
    return None


def _build_strings(pv: dict[str, Any]) -> list[StringDesign]:
    series = pv.get("modules_per_string")
    parallel = pv.get("number_of_strings")
    if series is None or parallel is None:
        # Leave empty rather than guess a series/parallel split - planset's
        # own compute_system() synthesizes a placeholder string and warns,
        # which is the honest behavior when actual stringing isn't known.
        return []
    return [
        StringDesign(
            name="String bank A",
            module_model=pv.get("module_model") or "PV Module",
            modules_in_series=int(series),
            parallel_strings=int(parallel),
            inverter_index=0,
            mppt_index=1,
        )
    ]


def _build_meta(
    project: dict[str, Any],
    pv: dict[str, Any],
    customer_name: Optional[str],
    company: Optional[str],
    designer: Optional[str],
) -> ProjectMeta:
    location = project.get("location")
    dc_capacity = pv.get("DC_capacity")
    title_suffix = f"{dc_capacity:.2f} kW" if dc_capacity is not None else "EDC Import"
    project_name = f"{location or ('EDC Project ' + str(project.get('project_id', '')))} \u2014 {title_suffix}"[:120]

    address = Address(
        line1=location or "Address not captured by EDC export",
        city="",
        state=project.get("state") or "GA",
        zip="",
        county=project.get("county") or "",
    )

    default_codes = ProjectMeta.model_fields["governing_codes"].default_factory()
    nec_edition = project.get("NEC_edition")
    if nec_edition:
        codes = [c for c in default_codes if "National Electrical Code" not in c]
        codes.append(f"{nec_edition} National Electrical Code (NEC) as adopted by AHJ")
    else:
        codes = default_codes

    return ProjectMeta(
        project_name=project_name,
        customer_name=customer_name or "TBD \u2014 customer identity not captured by EDC",
        address=address,
        utility=project.get("utility_provider") or "",
        ahj=project.get("AHJ") or "",
        designer=designer or "",
        company=company or "",
        prepared_date=date.today().isoformat(),
        revision="0",
        revision_note="IMPORTED FROM ELECTRICAL DESIGN COMPILER \u2014 ENGINEERING REVIEW REQUIRED",
        governing_codes=codes,
    )


def _build_notes(
    project: dict[str, Any],
    topology: dict[str, Any],
    validation: dict[str, Any],
    architecture: str,
    ic: dict[str, Any],
) -> tuple[list[str], list[str]]:
    rationale = topology.get("architecture_rationale") or ""
    construction = [
        "Imported from Electrical Design Compiler (EDC) export.",
        f"EDC project_id: {project.get('project_id', 'unknown')}",
        f"EDC architecture: {architecture}" + (f" \u2014 {rationale}" if rationale else ""),
        "EDC does not model multiple service disconnects or GridBOSS-style multi-port "
        "interconnection; confirm actual interconnection topology (single vs. dual-disco, "
        "mid-panel GridBOSS, etc.) in this planset before finalizing.",
    ]
    utility_requirements = ic.get("utility_requirements")
    if utility_requirements:
        construction.append(f"Utility requirements (per EDC): {utility_requirements}")

    electrical = [
        "Engineering review required: the data below was produced by an upstream Electrical "
        "Design Compiler, not entered directly in this tool.",
    ]
    overall_status = validation.get("overall_status")
    if overall_status and overall_status != "PASS":
        electrical.append(f"EDC overall validation status: {overall_status}. See flagged items below.")
    for result in validation.get("results", []):
        status = result.get("status")
        if status not in ("FAIL", "WARNING", "ENGINEERING_INPUT_REQUIRED"):
            continue
        missing_input = result.get("missing_input")
        label = missing_input.get("missing_item") if missing_input else None
        message = result.get("message", "")
        electrical.append(f"[{status}] {(label + ': ') if label else ''}{message}")

    return construction, electrical
