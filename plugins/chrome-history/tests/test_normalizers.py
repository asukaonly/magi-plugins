from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType


def _load_normalizers() -> ModuleType:
    module_path = Path(__file__).resolve().parents[1] / "normalizers.py"
    spec = importlib.util.spec_from_file_location("chrome_history_normalizers", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_fact_hints_uses_l2_graph_hint_contract() -> None:
    normalizers = _load_normalizers()

    hints = normalizers.build_fact_hints(
        {
            "url": "https://github.com/asukaonly/magi",
            "domain": "github.com",
            "title": "asukaonly/magi",
            "visit_time": 1710000000.0,
            "visit_count": 1,
        }
    )

    assert hints == [
        {
            "subject_ref": "user:self",
            "subject_type": "user",
            "predicate": "VIEWED",
            "object_ref": "site:github.com",
            "object_type": "software",
            "fact_kind": "interaction_evidence",
            "origin_mode": "source_structured",
            "confidence": 0.78,
            "observed_at": 1710000000.0,
            "attributes": {
                "domain": "github.com",
                "label": "github.com",
                "source_kind": "site",
            },
        }
    ]
