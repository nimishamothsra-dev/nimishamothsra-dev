#!/usr/bin/env python3
"""FCE -> Arize AX setup (replaces the retired Phoenix Cloud space; set up 30 Nov 2026).

Reads the FCE data tables from n8n and writes them to Arize AX:

  dataset   upload fce_test_cases as the AX dataset "fce-test-cases"
  configs   create the AX annotation configs that FCE eval results are written to
  backfill  replay saved eval events (fce_eval_events + fce_runs) into the AX project
            "fce-content-engine" as traces, with check results as span annotations
  check     show what the space holds (projects, datasets, annotation configs)
  all       dataset + configs + backfill

Uses only the Python standard library. Configure with environment variables:

  ARIZE_API_KEY    Arize AX API key (Settings -> API Keys)
  ARIZE_SPACE_ID   Space ID shown at the top of the AX home page
  N8N_BASE_URL     e.g. https://<you>.app.n8n.cloud
  N8N_API_KEY      n8n API key (n8n Settings -> n8n API)

The trace/span ids are the same deterministic ids FCE | Eval Export sends to
Langfuse, so a run can be found in both tools by its trace id. Re-running
backfill sends the same ids again; AX may then show duplicate spans, so run it once.
"""
import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import datetime, timezone

AX_API = "https://api.arize.com"
AX_OTLP = "https://otlp.arize.com/v1/traces"
AX_PROJECT = "fce-content-engine"
DATASET_NAME = "fce-test-cases"


def env(name):
    v = os.environ.get(name, "").strip()
    if not v:
        sys.exit(f"Set {name} first (see the top of this script).")
    return v


def http(method, url, body=None, headers=None, ok=(200, 201, 202, 204)):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            status, text = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode()
    if text.lstrip().startswith("<"):
        raise RuntimeError(f"{method} {url}: got an HTML page instead of the API (HTTP {status}). Wrong address?")
    if status not in ok:
        raise RuntimeError(f"{method} {url}: HTTP {status} {text[:500]}")
    return status, (json.loads(text) if text.strip() else {})


def ax(method, path, body=None, ok=(200, 201, 202, 204)):
    return http(method, AX_API + path, body, {"Authorization": "Bearer " + env("ARIZE_API_KEY")}, ok)


# ---------------------------------------------------------------- n8n data tables
def n8n_rows(table_name):
    base, key = env("N8N_BASE_URL").rstrip("/"), env("N8N_API_KEY")
    h = {"X-N8N-API-KEY": key}
    tables, cur = [], None
    while True:
        _, d = http("GET", f"{base}/api/v1/data-tables?limit=250" + (f"&cursor={cur}" if cur else ""), headers=h)
        tables += d.get("data", [])
        cur = d.get("nextCursor")
        if not cur:
            break
    match = [t for t in tables if t["name"] == table_name]
    if not match:
        sys.exit(f"n8n data table {table_name} not found")
    rows, cur = [], None
    while True:
        _, d = http("GET", f"{base}/api/v1/data-tables/{match[0]['id']}/rows?limit=250" + (f"&cursor={cur}" if cur else ""), headers=h)
        rows += d.get("data", [])
        cur = d.get("nextCursor")
        if not cur:
            return rows


# ---------------------------------------------------------------- dataset
def cmd_dataset(args):
    space = env("ARIZE_SPACE_ID")
    _, existing = ax("GET", f"/v2/datasets?space_id={urllib.parse.quote(space)}&limit=100")
    if any(d.get("name") == args.dataset_name for d in existing.get("datasets", [])):
        print(f"dataset: '{args.dataset_name}' already exists, left unchanged (use --dataset-name to upload a new copy)")
        return
    rows = [r for r in n8n_rows("fce_test_cases") if args.include_inactive or r.get("active") is not False]
    s = lambda v: "" if v is None else v if isinstance(v, str) else json.dumps(v)
    examples = [{"test_case_id": s(r.get("test_case_id")), "suite": s(r.get("suite")), "target": s(r.get("target")),
                 "input": s(r.get("input_json")), "expected_output": s(r.get("expected_json")),
                 "notes": s(r.get("notes")), "active": "true" if r.get("active") is not False else "false"} for r in rows]
    if not examples:
        sys.exit("dataset: fce_test_cases has no rows")
    _, d = ax("POST", "/v2/datasets", {"name": args.dataset_name, "space_id": space, "examples": examples[:1000]})
    print(f"dataset: created '{args.dataset_name}' with {len(examples[:1000])} examples (id {d.get('id', '?')})")


# ---------------------------------------------------------------- span builder (Python port of FCE | Eval Export)
def _fnv(text, seed):
    h1, h2 = (0x811C9DC5 ^ seed) & 0xFFFFFFFF, (0x01000193 + seed) & 0xFFFFFFFF
    units = text.encode("utf-16-le")
    for i in range(0, len(units), 2):
        c = units[i] | (units[i + 1] << 8)
        h1 = ((h1 ^ c) * 16777619) & 0xFFFFFFFF
        h2 = ((h2 + c) * 2246822519) & 0xFFFFFFFF
    return f"{h1:08x}{h2:08x}"


def _hex(text, n):
    out, seed = "", 0
    while len(out) < n:
        out += _fnv(text, seed)
        seed += 1
    return out[:n]


def _ms(v):
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000) if v else None
    except ValueError:
        return None


def _s(v):
    return "" if v is None else v if isinstance(v, str) else json.dumps(v, separators=(",", ":"))


def _num(v):
    try:
        f = float(v)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _score(e):
    num = _num(e.get("score")) if e.get("score") not in (None, "") else None
    has = (e.get("decision") not in (None, "")) or e.get("passed") in (True, False) or num is not None
    if not has:
        return None
    if num is None:
        num = 1 if e.get("passed") is True else 0 if e.get("passed") is False else None
    passed = e.get("passed")
    label = _s(e.get("decision") or ("PASS" if passed is True else "FAIL" if passed is False else ""))
    return {"name": _s(e.get("event_type") or e.get("stage_name") or "check"), "label": label, "score": num,
            "explanation": _s(e.get("error_message") or "")[:2000]}


def build(events, run):
    evs = [e for e in events if isinstance(e, dict)]
    run_id = _s((run or {}).get("run_id") or evs[0].get("eval_run_id"))
    tid, root_id = _hex("trace|" + run_id, 32), _hex("span|" + run_id + "|root", 16)
    times = [t for t in (_ms(e.get("event_created_at")) for e in evs) if t is not None]
    start = (run and _ms(run.get("started_at"))) or (min(times) if times else int(time.time() * 1000))
    end = max((run and _ms(run.get("finished_at"))) or 0, max(times) if times else 0, start + 1)
    wf = _s((run or {}).get("workflow") or evs[0].get("workflow_name") or "FCE")
    spans, scores = [], []
    if run:
        spans.append({"id": root_id, "parent": None, "name": wf, "start": start, "end": end,
                      "error": any(e.get("error_flag") is True for e in evs),
                      "attrs": {"fce.run_id": run_id, "fce.workflow": wf, "fce.mode": _s(run.get("mode")), "fce.test_run_id": _s(evs[0].get("test_run_id"))}})
    for i, e in enumerate(evs):
        key = run_id + "|" + _s(e.get("eval_event_id") or i)
        s = _ms(e.get("event_created_at")) or start
        lat = _num(e.get("latency_ms"))
        st = s - lat if lat and lat > 0 else s
        sp = {"id": _hex("span|" + key, 16), "parent": root_id if run else None,
              "name": " · ".join(_s(x) for x in (e.get("stage_name"), e.get("event_type")) if x) or "event",
              "start": st, "end": max(s, st + 1), "error": e.get("error_flag") is True,
              "attrs": {"fce.event_id": _s(e.get("eval_event_id")), "fce.stage": _s(e.get("stage_name")), "fce.node": _s(e.get("node_name")),
                        "fce.event_type": _s(e.get("event_type")), "fce.evaluation_kind": _s(e.get("evaluation_kind")), "fce.decision": _s(e.get("decision")),
                        "fce.item_id": _s(e.get("item_id")), "fce.record_key": _s(e.get("record_key")), "fce.model": _s(e.get("model_name")),
                        "fce.provider": _s(e.get("provider")), "fce.prompt_version": _s(e.get("prompt_version")),
                        "fce.cost_usd": "" if e.get("estimated_cost_usd") is None else _s(e.get("estimated_cost_usd")),
                        "fce.error_message": _s(e.get("error_message"))[:2000],
                        "input.value": _s(e.get("input_snapshot_json"))[:20000], "output.value": _s(e.get("output_snapshot_json"))[:20000]}}
        spans.append(sp)
        sc = _score(e)
        if sc:
            scores.append({**sc, "span_id": sp["id"]})

    def attr(k, v):
        return {"key": k, "value": {"boolValue": v} if isinstance(v, bool) else {"doubleValue": v} if isinstance(v, (int, float)) else {"stringValue": _s(v)}}

    b64 = lambda h: base64.b64encode(bytes.fromhex(h)).decode()
    otlp = {"resourceSpans": [{"resource": {"attributes": [attr("service.name", "fce-content-engine"), attr("openinference.project.name", AX_PROJECT)]},
                               "scopeSpans": [{"scope": {"name": "fce-eval-export", "version": "2"}, "spans": [
                                   {"traceId": b64(tid), "spanId": b64(sp["id"]), **({"parentSpanId": b64(sp["parent"])} if sp["parent"] else {}),
                                    "name": sp["name"], "kind": 1, "startTimeUnixNano": str(int(sp["start"]) * 1000000), "endTimeUnixNano": str(int(sp["end"]) * 1000000),
                                    "attributes": [attr(k, v) for k, v in sp["attrs"].items() if v != ""] + [attr("openinference.span.kind", "EVALUATOR" if sp["parent"] else "CHAIN")],
                                    "status": {"code": 2 if sp["error"] else 1}} for sp in spans]}]}]}
    configs, annotations = OrderedDict(), []
    for sc in scores:
        text = " · ".join(x for x in (sc["label"], sc["explanation"]) if x)[:2000]
        if sc["score"] is not None and 0 <= sc["score"] <= 1:
            configs[sc["name"]] = {"name": sc["name"], "annotation_config_type": "CONTINUOUS", "minimum_score": 0, "maximum_score": 1, "optimization_direction": "MAXIMIZE"}
            v = {"name": sc["name"], "score": sc["score"], **({"text": text} if text else {})}
        elif sc["score"] is not None and -10000 <= sc["score"] <= 10000:
            n = sc["name"] + ".count"
            configs[n] = {"name": n, "annotation_config_type": "CONTINUOUS", "minimum_score": -10000, "maximum_score": 10000, "optimization_direction": "NONE"}
            v = {"name": n, "score": sc["score"], **({"text": text} if text else {})}
        elif text:
            n = sc["name"] + ".label"
            configs[n] = {"name": n, "annotation_config_type": "FREEFORM"}
            v = {"name": n, "text": text}
        else:
            continue
        annotations.append({"record_id": sc["span_id"], "values": [v]})
    return {"run_id": run_id, "trace_id": tid, "start": start, "otlp": otlp, "configs": list(configs.values()), "annotations": annotations}


# ---------------------------------------------------------------- configs / backfill
def ensure_configs(configs):
    space, made = env("ARIZE_SPACE_ID"), 0
    for c in configs:
        status, _ = ax("POST", "/v2/annotation-configs", {**c, "space_id": space}, ok=(200, 201, 409))
        made += status != 409
    return made


def project_id(wait_s=0):
    space, t0 = env("ARIZE_SPACE_ID"), time.time()
    while True:
        _, d = ax("GET", f"/v2/projects?space_id={urllib.parse.quote(space)}&name={AX_PROJECT}")
        p = [x for x in d.get("projects", []) if x.get("name") == AX_PROJECT]
        if p:
            return p[0]["id"]
        if time.time() - t0 > wait_s:
            return None
        time.sleep(5)


def load_runs():
    events = [e for e in n8n_rows("fce_eval_events") if not e.get("test_run_id")]
    runs = {r["run_id"]: r for r in n8n_rows("fce_runs") if r.get("run_id")}
    grouped = OrderedDict()
    for e in sorted(events, key=lambda e: _s(e.get("event_created_at"))):
        grouped.setdefault(_s(e.get("eval_run_id")) or "UNSPECIFIED", []).append(e)
    return [build(evs, runs.get(rid)) for rid, evs in grouped.items()]


def cmd_configs(args):
    built = load_runs()
    names = OrderedDict((c["name"], c) for b in built for c in b["configs"])
    print(f"configs: {ensure_configs(names.values())} created, {len(names)} needed")


def cmd_backfill(args):
    space = env("ARIZE_SPACE_ID")
    built = load_runs()
    print(f"backfill: {len(built)} runs, {sum(len(b['otlp']['resourceSpans'][0]['scopeSpans'][0]['spans']) for b in built)} spans, "
          f"{sum(len(b['annotations']) for b in built)} annotations")
    if args.dry_run:
        return
    ensure_configs(OrderedDict((c["name"], c) for b in built for c in b["configs"]).values())
    for b in built:
        http("POST", AX_OTLP, b["otlp"], {"authorization": "Bearer " + env("ARIZE_API_KEY"), "arize-space-id": space})
    print("backfill: traces sent")
    pid = project_id(wait_s=180)
    if not pid:
        sys.exit("backfill: project did not appear in AX within 3 minutes; re-run with --annotations-only later")
    anns = [a for b in built for a in b["annotations"]]
    earliest = min(b["start"] for b in built) - 86400000
    window = {"start_time": datetime.fromtimestamp(earliest / 1000, timezone.utc).isoformat().replace("+00:00", "Z")}
    for i in range(0, len(anns), 500):
        batch = anns[i:i + 500]
        for attempt in range(12):  # spans can take a short while to become searchable
            try:
                ax("POST", "/v2/spans/annotate", {"project_id": pid, **window, "annotations": batch})
                break
            except RuntimeError as e:
                if "404" not in str(e) or attempt == 11:
                    raise
                time.sleep(10)
    print(f"backfill: {len(anns)} annotations written to project {AX_PROJECT}")


def cmd_check(args):
    space = urllib.parse.quote(env("ARIZE_SPACE_ID"))
    for path, key in (("/v2/projects?space_id=" + space, "projects"), ("/v2/datasets?space_id=" + space, "datasets"),
                      ("/v2/annotation-configs?space_id=" + space + "&limit=100", "annotation_configs")):
        _, d = ax("GET", path)
        print(f"{key}: " + ", ".join(x.get("name", "?") for x in d.get(key, [])))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["dataset", "configs", "backfill", "check", "all"])
    p.add_argument("--dataset-name", default=DATASET_NAME)
    p.add_argument("--include-inactive", action="store_true", help="also upload test cases marked inactive")
    p.add_argument("--dry-run", action="store_true", help="backfill: only count what would be sent")
    a = p.parse_args()
    if a.command in ("dataset", "all"):
        cmd_dataset(a)
    if a.command == "configs":
        cmd_configs(a)
    if a.command in ("backfill", "all"):
        cmd_backfill(a)
    if a.command == "check":
        cmd_check(a)


if __name__ == "__main__":
    main()
