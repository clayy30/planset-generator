"""Test-only helper: runs the real EDC compiler in-process instead of over
HTTP, so workflow tests exercise the actual compiler/validation code
(not a hand-written fake result) without needing a live EDC server
running. Production code always goes through edc_client.EdcClient (a real
HTTP call) - this is strictly a test double for that one network hop.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

# The EDC lives in a sibling repo checkout for this local prototype. Set
# EDC_REPO_PATH to override (e.g. ~/pv-electrical-design-engine on the
# Mac Mini); defaults to this cloud sandbox's checkout location.
EDC_ROOT = Path(os.environ.get("EDC_REPO_PATH", "/home/user/pv-electrical-design-engine")).expanduser()
if str(EDC_ROOT) not in sys.path:
    sys.path.insert(0, str(EDC_ROOT))


class InProcessEdcClient:
    """Drop-in replacement for edc_client.EdcClient for tests: same
    .compile(project_id, form) -> edm_bundle interface, but calls the real
    EDC compiler directly in this process instead of over HTTP.
    """

    def compile(self, project_id: str, form: dict[str, Any]) -> dict[str, Any]:
        from app.compiler.edc import ElectricalDesignCompiler
        from app.export.edm_export import export_bundle
        from app.models.input_form import ProjectInputForm

        edc_form = ProjectInputForm.model_validate(form)
        edm = ElectricalDesignCompiler().compile(edc_form)
        return export_bundle(edm)

    def health(self) -> bool:
        return True
