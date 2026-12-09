#!/usr/bin/env python3
"""Offline assertions about the monitor's report delivery, alert dedup, view derivation, dataset listing and nightly-analysis checks.

Run: python3 scripts/test-monitor.py   (needs PyYAML and requests; no network, no GCP)
Exit 0 = pass, 1 = a property is broken, 2 = the harness could not run.

Cloud Logging and the Slack webhook are the seams replaced here: log entries are fed to
LogAlerter through a stub client, and send_slack_message is swapped in main's namespace, so
what is driven is the decision logic over a real SQLite dedup database.
"""

import os
import sys
import tempfile
import types
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import checks  # noqa: E402
from checks import check  # noqa: E402
from paths import ROOT  # noqa: E402

try:
    import requests  # noqa: F401
    import yaml  # noqa: F401
except ImportError as exc:
    checks.die(f"{exc.name} is missing")


class _Entry:
    def __init__(self, container, message, severity="ERROR"):
        self.resource = types.SimpleNamespace(labels={"container_name": container})
        self.payload = message
        self.severity = severity
        self.timestamp = datetime(2026, 10, 22, 7, 0, tzinfo=timezone.utc)


class _LoggingClient:
    entries: list = []

    def __init__(self, project=None):
        pass

    def list_entries(self, **_):
        return list(self.entries)


def _stub_google():
    google = sys.modules.setdefault("google", types.ModuleType("google"))
    cloud = sys.modules.setdefault("google.cloud", types.ModuleType("google.cloud"))
    google.cloud = cloud
    logging_stub = types.ModuleType("google.cloud.logging")
    logging_stub.Client = _LoggingClient
    logging_stub.ASCENDING = "asc"
    sys.modules["google.cloud.logging"] = logging_stub
    cloud.logging = logging_stub
    bigquery_stub = types.ModuleType("google.cloud.bigquery")
    bigquery_stub.Client = lambda project=None: None
    sys.modules["google.cloud.bigquery"] = bigquery_stub
    cloud.bigquery = bigquery_stub
    api_core = sys.modules.setdefault("google.api_core", types.ModuleType("google.api_core"))
    exceptions = types.ModuleType("google.api_core.exceptions")
    exceptions.NotFound = type("NotFound", (Exception,), {})
    sys.modules["google.api_core.exceptions"] = exceptions
    api_core.exceptions = exceptions


_stub_google()
from monitor import alerter, bq_summary, health, main, views  # noqa: E402


def run_main(db, entries, delivered):
    """One monitor run, alerts only, against the dedup DB `db`. Returns (exit, posted blocks)."""
    _LoggingClient.entries = entries
    posted = []

    def send(url, blocks):
        posted.append(blocks)
        return delivered

    main.send_slack_message = send
    sys.argv = ["monitor", "--alerts"]
    os.environ.update(GCP_PROJECT="p", MONITOR_DB_PATH=db, SLACK_WEBHOOK_URL="https://hook")
    return main.main(), posted


def alert_text(posted):
    return " ".join(str(b) for blocks in posted for b in blocks)


def test_delivery(tmp):
    db = os.path.join(tmp, "monitor.db")
    entries = [_Entry("chat-backend", "ERROR: boom 1")]

    code, posted = run_main(db, entries, delivered=False)
    check("failed delivery exits non-zero", code == 1, str(code))
    check("failed delivery attempted a post", len(posted) == 1)

    code, posted = run_main(db, entries, delivered=True)
    check("retry after a failed delivery re-sends the alert", "boom" in alert_text(posted), alert_text(posted))
    check("successful delivery exits 0", code == 0, str(code))

    code, posted = run_main(db, entries, delivered=True)
    check("a delivered alert is not re-sent", "boom" not in alert_text(posted), alert_text(posted))
    check("run with only seen alerts exits 0", code == 0, str(code))

    os.environ.pop("SLACK_WEBHOOK_URL")
    db2 = os.path.join(tmp, "nohook.db")
    _LoggingClient.entries = entries
    sys.argv = ["monitor", "--alerts"]
    os.environ["MONITOR_DB_PATH"] = db2
    check("no webhook configured: exits 0", main.main() == 0)
    a = alerter.LogAlerter()
    check("no webhook configured: stdout is the report, so the alert is marked seen", a.check() == [])


def test_check_is_read_only(tmp):
    os.environ.update(GCP_PROJECT="p", MONITOR_DB_PATH=os.path.join(tmp, "ro.db"))
    _LoggingClient.entries = [_Entry("db-api", "ERROR: x"), _Entry("db-api", "ERROR: x")]
    a = alerter.LogAlerter()
    first = a.check()
    check("one grouped alert with count 2", [(s.service, [e.count for e in s.alerts]) for s in first] == [("db-api", [2])])
    check("alert carries its dedup key", bool(first and first[0].alerts[0].dedup_key))
    check("check() commits nothing", len(a.check()) == 1)
    a.mark_seen(first)
    check("mark_seen suppresses the next check", a.check() == [])
    a.mark_seen(first)
    check("mark_seen is idempotent", a.check() == [])


def test_volatile_tokens_collapse(tmp):
    """Repeats of one event differ only in tokens the source stamps per line."""
    groups = {
        "nginx": [
            '2026/12/03 16:45:53 [error] 22#22: *230410 limiting requests, excess: 30.488 by zone '
            '"api_rate", client: 35.191.161.110, server: , request: "POST /api/v1/x HTTP/1.1"',
            '2026/12/03 16:45:54 [error] 23#23: *230417 limiting requests, excess: 30.204 by zone '
            '"api_rate", client: 35.191.80.9, server: , request: "POST /api/v1/x HTTP/1.1"',
        ],
        "oauth2-proxy": [
            "[2026/12/08 14:59:28] [oauthproxy.go:835] Error obtaining application redirect: bad",
            "[2026/12/08 15:01:30] [oauthproxy.go:835] Error obtaining application redirect: bad",
        ],
        "postgres": [
            '2026-12-08 15:45:07.727 UTC [34730] ERROR:  duplicate key value violates "pk3"',
            '2026-12-08 15:47:07.540 UTC [36990] ERROR:  duplicate key value violates "pk3"',
        ],
        "chat-backend": [
            "WARNING: cannot identify image file <_io.BytesIO object at 0x7f94600f44a0>",
            "WARNING: cannot identify image file <_io.BytesIO object at 0x7f9460112b60>",
        ],
    }
    os.environ.update(GCP_PROJECT="p", MONITOR_DB_PATH=os.path.join(tmp, "volatile.db"))
    _LoggingClient.entries = [_Entry(c, m) for c, msgs in groups.items() for m in msgs]
    got = {s.service: [e.count for e in s.alerts] for s in alerter.LogAlerter().check()}
    for container in groups:
        check(f"{container}: two repeats are one alert", got.get(container) == [2], str(got.get(container)))

    # the request line is what tells one rate-limited route from another, so it must survive
    _LoggingClient.entries = [
        _Entry("nginx", groups["nginx"][0]),
        _Entry("nginx", groups["nginx"][0].replace("/api/v1/x", "/api/v1/y")),
    ]
    os.environ["MONITOR_DB_PATH"] = os.path.join(tmp, "volatile2.db")
    got = [e.count for s in alerter.LogAlerter().check() for e in s.alerts]
    check("different request lines stay separate alerts", got == [1, 1], str(got))


def test_views(tmp):
    with open(os.path.join(ROOT, "configs", "datasets.yaml")) as fh:
        config = yaml.safe_load(fh)
    monitored = views.monitored_views(config)
    tables = list(config["tables"])
    check("every monitored view is a table", set(monitored) <= set(tables), str(set(monitored) - set(tables)))
    check("API_VIEWS are monitored", views.API_VIEWS <= set(monitored), str(views.API_VIEWS - set(monitored)))
    check("credible_sets_v is monitored", "credible_sets_v" in monitored)
    check("a single-source view is not monitored", "gene_annotations_v" not in monitored)
    check("only colocalization_v carries resource1/resource2", views.dual_resource_views(config) == {"colocalization_v"},
          str(views.dual_resource_views(config)))

    synthetic = {
        "tables": {"b_v": {}, "a_v": {}, "c_v": {}, "coloc_credsets_v": {}},
        "dataset_to_resource_rules": [
            {"pattern": "X%", "resource": "x", "applies_to": ["a_v", "coloc_credsets_v", "missing_v"]},
            {"pattern": "Y", "resource": "y", "applies_to": ["b_v"]},
            {"pattern": "*", "resource": "LOWER(dataset)"},
        ],
        "profiles": {"p": {"datasets": {"dx": {"resource": "x"}, "dy": {"resource": "y"}}}},
    }
    check("tables order, rule-covered only, unknown views dropped",
          views.monitored_views(synthetic) == ["b_v", "a_v", "coloc_credsets_v"],
          str(views.monitored_views(synthetic)))

    s = bq_summary.BigQuerySummary(project="p", config_path="unused", profile="p")
    s._config = synthetic
    got = {k: sorted(v) for k, v in s._get_config_expected().items()}
    check("rule views expect their profile's resources; API views expect none from rules",
          got == {"b_v": ["y"], "a_v": ["x"], "coloc_credsets_v": []}, str(got))

    s = bq_summary.BigQuerySummary(project="p", config_path=os.path.join(tmp, "absent.yaml"), profile="p")
    out = s.run()
    check("no derivable views reports an error rather than an empty report",
          len(out) == 1 and "no monitored views" in (out[0]["error"] or ""), str(out))


def test_conversation_analysis():
    def run(outcome, hours=None):
        c = health.HealthChecker(config_profile="daly")
        if hours is not None:
            c.analysis_max_age_hours = hours
        asked = []

        def completed(h):
            asked.append(h)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        c._analysis_completed_within = completed
        (r,) = c.check_conversation_analysis()
        return r, asked

    r, asked = run(True, hours=24)
    check("a completed analysis run passes", r.status == "ok" and r.service == "analyze-conversations")
    check("the window asked for is the configured interval", asked == [24], str(asked))
    r, _ = run(False)
    check("no completed run in the window fails", r.status == "fail" and "no run completed" in r.error, str(r))
    r, _ = run(RuntimeError("403 denied"))
    check("an unanswerable log query fails rather than passing", r.status == "fail" and "403 denied" in r.error, str(r))

    for profile in ("daly", "finngen"):
        c = health.HealthChecker(config_profile=profile)
        c.check_service_health = c.check_datasets = c.check_cellxgene_release = lambda: []
        c._analysis_completed_within = lambda h: False
        got = [(x.service, x.status) for x in c.run_all()]
        check(f"{profile}: run_all carries the analysis check", got == [("analyze-conversations", "fail")], str(got))

    # what main does with it: the failure reaches the Slack report under its own service
    blocks = main._format_health_blocks([run(False)[0]])
    text = blocks[1]["text"]["text"]
    check("a missed run is a red line in the report", ":red_circle: *analyze-conversations*" in text and "nightly_run" in text, text)


def run_datasets(profile, listings):
    """check_datasets against the real datasets.yaml, results-api answering `listings`
    ({path: [dataset_id, ...]}; a path absent from it answers HTTP 404)."""
    c = health.HealthChecker(
        config_profile=profile, datasets_config_path=os.path.join(ROOT, "configs", "datasets.yaml")
    )
    calls = []

    def get(service, check_name, url, auth=False):
        path = "/" + url.split("/", 3)[3].split("?")[0]
        calls.append(path)
        if path not in listings:
            return health.CheckResult(service=service, check=check_name, status="fail", error="HTTP 404")
        r = health.CheckResult(service=service, check=check_name, status="ok")
        r.details["response_json"] = [{"dataset_id": d} for d in listings[path]]
        return r

    c._http_get = get
    res = c.check_datasets()
    return {r.check: r for r in res}, calls


def test_on_request_datasets():
    with open(os.path.join(ROOT, "configs", "datasets.yaml")) as fh:
        config = yaml.safe_load(fh)
    for profile in ("finngen", "daly"):
        c = health.HealthChecker(config_profile=profile)
        expected = c._extract_expected_datasets(config)
        flagged = sorted(k for k, v in expected.items() if v.get("on_request") is True)
        ordinary = sorted(k for k in expected if k not in flagged)
        listings = {"/api/v1/datasets": ordinary, "/api/v1/datasets/on_request": flagged}
        res, calls = run_datasets(profile, listings)
        bad = sorted(k for k, r in res.items() if r.status != "ok")
        check(f"{profile}: every dataset found where results-api lists it", bad == [], str(bad))
        check(f"{profile}: on_request listing queried only when the profile has flagged datasets",
              ("/api/v1/datasets/on_request" in calls) == bool(flagged), str(calls))
        if flagged:
            res, _ = run_datasets(profile, {"/api/v1/datasets": ordinary, "/api/v1/datasets/on_request": []})
            bad = sorted(k for k, r in res.items() if r.status == "fail")
            check(f"{profile}: an on_request dataset results-api stops serving still fails",
                  bad == [f"dataset:{d}" for d in flagged], str(bad))
            res, _ = run_datasets(profile, {"/api/v1/datasets": ordinary})
            check(f"{profile}: an unavailable on_request listing fails its datasets, not the others",
                  sorted(k for k, r in res.items() if r.status == "fail")
                  == sorted(["on_request_datasets_endpoint"] + [f"dataset:{d}" for d in flagged]))
    check("finngen profile carries on_request datasets (else the cases above prove nothing)",
          any(v.get("on_request") for v in config["profiles"]["finngen"]["datasets"].values()))


def main_():
    test_on_request_datasets()
    test_conversation_analysis()
    with tempfile.TemporaryDirectory() as tmp:
        test_views(tmp)
        test_check_is_read_only(tmp)
        test_volatile_tokens_collapse(tmp)
        test_delivery(tmp)

    print(f"\n{checks.CHECKS - len(checks.FAILURES)}/{checks.CHECKS} passed")
    return 1 if checks.FAILURES else 0


if __name__ == "__main__":
    sys.exit(main_())
