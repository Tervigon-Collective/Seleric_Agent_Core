"""catalogue_src/objectives.yaml: complete records, and every metric they read exists in the catalogue."""
import json

from seleric_mcp.catalogue_service.loader import load_catalogue
from seleric_mcp.config import PROJECT_ROOT
from seleric_mcp.dataset_contracts import load_objectives


def test_records_are_complete_and_name_real_metrics():
    rec = load_objectives()
    a06 = rec["agents"]["A06"]
    known = set(load_catalogue(PROJECT_ROOT / "catalogue").metrics)
    used = {m for s in a06["sources"].values() for m in s["metrics"]}
    assert used <= known, used - known
    assert len(a06["metrics"]) == 24 and len(a06["composites"]) == 5
    for mid, m in a06["metrics"].items():
        assert {"label", "unit", "lever"} <= m.keys(), mid
        assert sum(k in m for k in ("top", "compute", "missing")) == 1, mid
        for term in (t for part in ("top", "bottom") for product in m.get(part, []) for t in product):
            source, metric = term.split(".")
            assert metric in a06["sources"][source]["metrics"], term
    for cid, c in a06["composites"].items():
        assert abs(sum(i["weight"] for i in c["inputs"]) - 1) < 1e-9, cid
        assert all(i.get("metric") in a06["metrics"] or i.get("missing") for i in c["inputs"]), cid
    assert [k for k, g in rec["goals"].items() if g["active"]] == ["G1"]
    assert set(a06["share"].values()) - {"A05"} <= rec["inputs"].keys()


def test_records_are_json_safe():
    json.dumps(load_objectives(), default=str)
