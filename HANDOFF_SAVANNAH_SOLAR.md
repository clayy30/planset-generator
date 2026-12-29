# Savannah Solar Power — EDC + Planset Integration: Handoff

Pilot status report for the assignment: "Integrate the existing Electrical
Design Compiler (EDC) and Planset Generator with Cando's existing SLD
Builder and solar operations tools... Success is a single repeatable
process where I enter the information once, Cando identifies anything
missing, an engineer reviews it, and the exact same verified project
record powers every downstream document."

This is a contained, local, synthetic-data pilot. **No live customer data,
permit submissions, or engineering approvals were made or fabricated.**

## What actually works today (verified, not claimed)

### 1. The architectural gap named in the assignment is fixed

> "Current planset API renders before compiling; its saved-project
> generation endpoint does not enforce the compiler."

It doesn't anymore. Both `POST /api/projects/{id}/generate` and the
"ephemeral" `POST /api/generate` now run every project through the same
gate before deciding what to produce:

- **Not release-ready** (never compiled, compiled with unresolved issues,
  or edited since approval): the full multi-sheet packet still renders —
  nothing is hidden — but with an unmissable red banner sheet in front:
  **"ENGINEERING REVIEW DRAFT — NOT FOR CONSTRUCTION, PERMIT SUBMISSION,
  OR CUSTOMER RELEASE,"** listing the exact missing-information checklist.
- **Release-ready** (compiled, reviewed, approved, unchanged since): the
  banner is omitted, and generation stamps a `sha256` output-manifest
  entry and advances the project to `PERMIT_PACKET`.
- The `GET .../planset` view endpoint uses the same check but never
  mutates state — looking at a page can't turn a draft into a packet.

Verified over real HTTP with both services actually running (EDC on
`:8001`, planset-generator on `:8787`): created a project → confirmed it
renders as a draft → compiled through the live EDC → reviewed → approved
→ confirmed the final packet has no banner → edited a module quantity →
confirmed approval was invalidated and the draft banner reappeared.

### 2. One canonical project record, versioned, with a real workflow

`backend/app/models.py`: `ProjectRecord` now carries `revision`,
`workflow_state` (`intake → needs_information → compiled →
engineering_review → approved → permit_packet`), `compile` (the EDC
result: architecture, overall status, missing-info checklist, the
content hash it was based on), `approval` (who, when, which hash), and
`output_manifest` (what was actually produced, hashed).

`backend/app/workflow.py` drives the state machine:
- Compiling always invalidates any prior approval first.
- Approval requires a named reviewer and an exact content-hash match to
  the compile it's approving — never approves data different from what
  was reviewed.
- Any edit after approval reverts the project to `needs_information` and
  clears the approval (`invalidate_if_stale`) — an approved record is
  never silently rewritten.
- `storage.save_project` used to rebuild a fresh record on every save,
  silently discarding `workflow_state`/`compile`/`approval`/`revision` —
  fixed to preserve them across saves.

### 3. The EDC compiles before anything renders — through a real bridge

`backend/app/edc_bridge.py` maps a `ProjectInput` into the EDC's own
input schema and calls the live EDC service (`backend/app/edc_client.py`,
`EDC_BASE_URL` env var, two independently-deployable services — not a
Python import of one into the other). The EDC's own validation rules
(NEC 690/705/706/250) run for real; nothing is pre-approved or faked.

### 4. Several real bridge gaps are closed, honestly

From the assignment's named list:
- **Inverter max DC input voltage**: new EDC field
  (`inverter_max_dc_voltage`), sourced from the catalog's `max_voc`, with
  a real NEC 690.7 pass/fail (not a warning) when a max is on file.
- **Unequal string lengths / multiple MPPTs**: new EDC `string_groups`
  field; heterogeneous `StringDesign` entries map through automatically.
- **Dual-disconnect / half-home**: `num_disconnects` threaded end to end.
- **Distinct service vs. busbar rating**: already separated, confirmed
  mapped correctly.
- **AC-coupled / hybrid backup configurations**: *this one had a real
  defect.* The bridge refused *any* project with more than one distinct
  inverter model, which meant AC-coupled ESS — a separate PV inverter
  plus a separate ESS inverter/gateway, two physical devices — could
  never actually compile. Added `InverterSpec.role` (`'pv'` / `'ess'`,
  optional, only meaningful with two distinct models); the bridge now
  maps exactly that one case and still refuses everything else by name.
  Verified `AC_COUPLED_ESS` now compiles end-to-end through the real EDC.

**Deliberately still refused, not approximated:** more than two distinct
inverter models, more than one distinct module type, and any two-inverter
system without explicit roles set. These raise `EdcBridgeError` with the
exact reason, land the project in `NEEDS_INFORMATION`, and block release.

### 5. A real, pre-existing silent-approximation risk, found and fixed

Found while writing synthetic-system tests, not reported by anyone:
`materials_catalog.find_inverter()` — the shared fuzzy matcher used for
UI autocomplete — matched a completely fabricated inverter
("Totally Fictional Co Imaginary Micro 9000") to a real catalog product
(Enphase IQ8+) purely because the word "micro" appeared in both. Since
the bridge treats a catalog hit as proof the equipment is real and uses
its specs in the compile, this could have silently fed wrong electrical
specs into a design that otherwise looked fully verified. Replaced the
bridge's lookup with a strict exact-manufacturer + exact-or-substring-model
match that still accepts real products given a longer label (e.g.
`"FlexBoss21 / IV-16000-HYB-AW"` against the catalog's `"FlexBoss21"`)
but no longer matches across manufacturers on a coincidental shared word.

### 6. Test results (reproducible, not just asserted here)

```
cd pv-electrical-design-engine && python3 -m pytest -q
  → 32 passed

cd planset-generator && /path/to/venv/bin/python -m pytest tests/ -q
  → 69 passed
```

The 69 include: the full reverse-bridge mapping and refusal behavior
(`test_edc_bridge.py`), the workflow state machine and its two real bugs
found-and-fixed during this work — a pre-merge/post-merge hash mismatch
that made every approval fail, and a stale-checklist ordering bug
(`test_workflow.py`) — the API-level compile/review/approve/generate gate
using FastAPI's `TestClient` (`test_api_gate.py`), and three independent,
hand-built synthetic systems (PV-only microinverter, AC-coupled ESS,
DC-coupled hybrid) each checked against missing values, fabricated
equipment, a real NEC 705.12(B) 120% rule failure, and unsupported
topology (`test_synthetic_systems.py`). Stale revision, duplicate
project ID, and deterministic output (identical input → identical hash
and architecture) are proven generically in `test_workflow.py`.

## What is explicitly NOT done, and why

**Blocked, not skipped:** points 2 (single intake form) and parts of 3
(roof/structural geometry) and 7 (keeping costing separate from
engineering) depend on `sld-builder`, `proposal-builder`, `roof-finder`,
and `roof-layout` from `~/Clay-Brain/tools/` on the Mac Mini. As of this
report, **none of those four are pushed to GitHub** — this cloud session
checked again just before writing this report (`list_repos` for
`sld-builder`, `clay-brain`: zero hits) — so there is nothing on this end
to read, inspect, or integrate against yet. The path to unblock this was
given earlier in this conversation (`git remote add` + `git push` for
each tool directory); it hasn't happened yet.

**Scoped out by design, not a bug:** any project with more than two
distinct inverter models, or more than one distinct module type, is
refused outright rather than approximated. A real multi-array,
multi-inverter design (beyond the one PV+ESS pair now supported) would
need a deeper EDC schema change (it currently represents at most one PV
array), which is a bigger lift than this pass and should be scoped
separately if Cando's real project mix needs it.

**Not attempted:** anything touching a live customer project, a real
permit submission, or an actual engineer's sign-off. Every test above
runs against synthetic fixtures built for this pilot.

## Recommended next steps for Cando

1. Push the four Mac Mini tool directories to GitHub (commands already
   given in this conversation) so they can actually be inspected.
2. Decide whether SLD Builder becomes the single intake form (per point 2)
   or whether a new intake surface is built — that's an architecture
   decision, not something to default into.
3. Once reachable, repeat this same discipline for each: document current
   behavior before changing it, make the compiler authoritative, refuse
   rather than approximate anything genuinely ambiguous.
4. Run this pilot's test suites (commands above) as a baseline before any
   further changes, so a regression is visible immediately.
