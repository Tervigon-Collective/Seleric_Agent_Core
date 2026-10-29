#!/usr/bin/env python3
"""Measure what each catalogue view can actually answer (semantic graph layer 2d): fill rate per dimension and the
last day with data, read through Cube the way the MCP reads it. Nothing here is written by hand.

For every view, the base measure is the first additive catalogue metric on it. A dimension's fill rate is the share
of that measure carried by rows where the dimension is set, over the last `--days` complete days. Freshness is the
last of those days on which the base measure is non-zero.

  uv run python scripts/measure_availability.py                      # Cube :4003, brand 20, 28 days
  uv run python scripts/measure_availability.py --brand 20 --days 28 --out doc/dependency_graph/availability.json

The output is read by scripts/build_dependency_graph.py (business_model.availability). Exit 1 if Cube is unreachable.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gate_common  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CAT = ROOT / "catalogue"
OUT = ROOT / "doc" / "dependency_graph" / "availability.json"
UNAVAILABLE_BELOW = 0.05  # a dimension filled on under 5% of the base measure cannot answer a split


def _query(url: str, tok: str, q: dict) -> list[dict] | str:
    req = urllib.request.Request(f"{url}/cubejs-api/v1/load?query=" + urllib.parse.quote(json.dumps(q)),
                                 headers={"Authorization": tok})
    for _ in range(120):
        try:
            d = json.load(urllib.request.urlopen(req, timeout=300))
        except urllib.error.HTTPError as e:
            d = json.loads(e.read() or b"{}")
        except Exception as e:  # noqa: BLE001
            return f"ERR {e}"
        if d.get("error") == "Continue wait":
            time.sleep(1)
            continue
        if d.get("error"):
            return "ERR " + str(d["error"])[:200]
        return d.get("data") or []
    return "ERR timeout"


def _total(rows: list[dict] | str, member: str) -> float | str:
    if isinstance(rows, str):
        return rows
    try:
        return float(rows[0].get(member) or 0) if rows else 0.0
    except (TypeError, ValueError):
        return 0.0


def plan(brand: str) -> list[dict]:
    """One entry per view: its date member, base measure and the catalogue dimensions mapped on it."""
    views = {v["name"]: v for v in yaml.safe_load((CAT / "views.yaml").read_text())["views"]}
    base: dict[str, list[tuple[bool, str]]] = {}
    for f in sorted((CAT / "metrics").glob("*.yaml")):
        m = yaml.safe_load(f.read_text())
        cm = m.get("cube_mapping") or {}
        if m.get("aggregation") == "additive" and m.get("status") != "broken" and cm.get("view") in views:
            # counts first: a signed amount (credits, refunds) makes a share meaningless
            base.setdefault(cm["view"], []).append((int(m.get("unit") != "count"), cm.get("measure") or f"{cm['view']}.{m['id']}"))
    dims: dict[str, list[tuple[str, str]]] = {}
    for f in sorted((CAT / "dimensions").glob("*.yaml")):
        for d in (yaml.safe_load(f.read_text()) or {}).get("dimensions", []):
            if d.get("is_time"):
                continue
            for view, member in (d.get("views") or {}).items():
                dims.setdefault(view, []).append((d["id"], member))
    out = []
    for name, v in views.items():
        if name not in base:
            continue
        date = v.get("date_dimension")
        out.append({"view": name, "date_member": f"{name}.{date}" if date else None,
                    "candidates": sorted(base[name]),
                    "dimensions": sorted(dims.get(name, []))})
    return out


def measure(url: str, tok: str, brand: str, days: int, workers: int) -> dict:
    end = datetime.date.today() - datetime.timedelta(days=1)
    start = end - datetime.timedelta(days=days - 1)
    rng = [start.isoformat(), end.isoformat()]
    views = plan(brand)
    defects: list[str] = []

    def scope(v: dict, extra: list[dict] | None = None) -> dict:
        q = {"measures": [v["measure"]], "timezone": "Asia/Kolkata",
             "filters": [{"member": f"{v['view']}.brand_id", "operator": "equals", "values": [brand]}] + (extra or [])}
        if v["date_member"]:
            q["timeDimensions"] = [{"dimension": v["date_member"], "dateRange": rng}]
        return q

    def pick(v: dict) -> dict:
        """The largest count measure on the view (else the largest other additive one); members Cube refuses are
        catalogue defects."""
        best: tuple[int, float, str] | None = None
        for rank, mem in v["candidates"]:
            total = _total(_query(url, tok, scope({**v, "measure": mem})), mem)
            if isinstance(total, str):
                defects.append(f"{mem}: {total}")
            elif total > 0 and (best is None or (-rank, total) > (-best[0], best[1])):
                best = (rank, total, mem)
        return {**v, "measure": best[2], "total": best[1]} if best else {**v, "measure": None, "total": None}

    with cf.ThreadPoolExecutor(workers) as ex:
        views = [v for v in ex.map(pick, views) if v["measure"]]
    jobs: list[tuple[str, str | None, dict]] = []
    for v in views:
        for dim_id, member in v["dimensions"]:
            jobs.append((v["view"], dim_id, scope(v, [{"member": member, "operator": "set"}])))
        if v["date_member"]:
            q = scope(v)
            q["timeDimensions"][0]["granularity"] = "day"
            jobs.append((v["view"], "__days__", q))

    def run(job):
        view, dim, q = job
        return view, dim, q["measures"][0], _query(url, tok, q)

    with cf.ThreadPoolExecutor(workers) as ex:
        results = list(ex.map(run, jobs))
    totals = {v["view"]: v["total"] for v in views}
    report: dict[str, dict] = {v["view"]: {"base_measure": v["measure"], "base_total": v["total"], "dimensions": {}}
                               for v in views}
    for view, dim, member, rows in results:
        total = totals[view]
        entry = report[view]
        if dim == "__days__":
            if isinstance(rows, str):
                entry["freshness_error"] = rows
                continue
            date_key = next((k for r in rows for k in r if k.endswith(".day")), None)
            live = sorted(str(r[date_key])[:10] for r in rows if date_key and float(r.get(member) or 0) != 0)
            entry["last_day_with_data"] = live[-1] if live else None
            entry["days_with_data"] = len(live)
        else:
            got = _total(rows, member)
            if isinstance(got, str):
                entry["dimensions"][dim] = {"error": got}
            else:
                fill = round(got / total, 4) if total else None
                entry["dimensions"][dim] = {"fill_rate": fill, "available": fill is not None and fill >= UNAVAILABLE_BELOW}
    return {"version": 1, "generated_by": "scripts/measure_availability.py", "brand": brand, "window": rng,
            "unavailable_below": UNAVAILABLE_BELOW, "measured_on": datetime.date.today().isoformat(), "views": report,
            "catalogue_defects": sorted(set(defects))}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default=os.environ.get("CUBE_URL", "http://127.0.0.1:4003"))
    ap.add_argument("--brand", default="20")
    ap.add_argument("--days", type=int, default=28)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args()
    data = measure(a.url, gate_common.token(gate_common.secret()), a.brand, a.days, a.workers)
    errors = [f"{v}.{d}" for v, e in data["views"].items() for d, x in e["dimensions"].items() if "error" in x]
    if all("error" in x for e in data["views"].values() for x in e["dimensions"].values()):
        print("FAIL every query errored: is Cube up?", errors[:3])
        return 1
    Path(a.out).write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    gaps = sorted(f"{v}.{d} ({x['fill_rate']:.0%})" for v, e in data["views"].items() for d, x in e["dimensions"].items()
                  if x.get("available") is False and x.get("fill_rate") is not None)
    print(f"wrote {a.out}: {len(data['views'])} views, {len(gaps)} unavailable dimensions, {len(errors)} errors")
    for d in data["catalogue_defects"]:
        print("  catalogue defect", d)
    for g in gaps:
        print("  unavailable", g)
    return 0


if __name__ == "__main__":
    sys.exit(main())
