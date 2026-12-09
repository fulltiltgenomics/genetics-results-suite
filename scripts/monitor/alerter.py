"""Cloud Logging alerter with SQLite-based deduplication."""

import hashlib
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from google.cloud import logging as cloud_logging

logger = logging.getLogger("monitor.alerter")


@dataclass
class AlertEntry:
    message: str
    severity: str
    count: int
    first_seen: str
    dedup_key: str = ""


@dataclass
class ServiceAlerts:
    service: str
    alerts: list[AlertEntry] = field(default_factory=list)


# patterns stripped during message normalization for dedup
_NORMALIZE_PATTERNS = [
    # ISO timestamps, and the slash-dated form nginx and oauth2-proxy write
    re.compile(r"\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}[.\d]*Z?"),
    re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I),  # UUIDs
    re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),  # IPv4 addresses
    re.compile(r"\b[0-9a-f]{16,}\b", re.I),  # long hex strings (trace/span IDs)
    re.compile(r"request[_-]?id[=: ]+\S+", re.I),  # request ID key-value pairs
    re.compile(r"\b\d+#\d+: (?:\*\d+ )?"),  # nginx worker pid#tid and connection number
    re.compile(r"\bexcess: [\d.]+"),  # nginx limit_req overshoot, different on every refusal
    re.compile(r"\[\d+\](?= [A-Z]+:)"),  # postgres backend pid ahead of the level
    re.compile(r"\b0x[0-9a-f]+\b", re.I),  # object addresses in python reprs
]

# (container, message regex) pairs whose log entries should be dropped before alerting.
# oauth2-proxy logs probing traffic at WARNING which would otherwise spam Slack.
_IGNORE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("oauth2-proxy", re.compile(r"Invalid redirect provided")),
    ("oauth2-proxy", re.compile(r"Invalid redirect generated")),
    ("oauth2-proxy", re.compile(r"Error while parsing OAuth2 state")),  # stale/bot callbacks
    # the IdP put ?error=... on the callback: crawlers mangling the authorize URL
    # (invalid_scope), scanners injecting into it (unsupported_response_type), or a login
    # page left open past the Keycloak auth session (temporarily_unavailable). All are
    # client-side and unactionable; a real scope misconfiguration shows up as nobody
    # being able to sign in, not as a log line worth paging on.
    ("oauth2-proxy", re.compile(r"Error while parsing OAuth2 callback")),
    # mcp-server's streamable-HTTP SSE streams are long-lived, so every pod restart kills
    # the open ones mid-response and nginx logs one line per connection. Scoped to /mcp:
    # a premature close on any other route still alerts, and a genuinely crash-looping
    # mcp-server is caught by the /healthz check rather than by these lines.
    ("nginx", re.compile(r'upstream prematurely closed connection.*request: "[A-Z]+ /mcp')),

    # --- rolling-restart signatures -----------------------------------------------
    # A deploy, or a GKE node upgrade recreating the pool, restarts every pod in
    # dependency order and each service logs its own side of the same event: postgres
    # drops its clients, keycloak goes with it, oauth2-proxy exits because it cannot
    # reach the IdP, and nginx has no upstream left to connect to. One node upgrade
    # produced ~30 alerts this way, none of them actionable and all of them stale by
    # the time the report is read. The lines that a restart does *not* explain are
    # deliberately absent from this list — see the note at the end of the block.

    # only ever logged when postgres is asked to shut down; an unplanned death logs
    # something else entirely, so this pattern cannot mask a crash
    ("postgres", re.compile(r"terminating connection due to administrator command")),
    # the other half of the /mcp SSE teardown already ignored above: nginx reports the
    # closed connection, uvicorn reports the handler that was still writing to it
    ("mcp-server", re.compile(r"ASGI callable returned without completing response")),
    # scoped to the *connect* phase, which is what an absent upstream looks like. A
    # timeout while reading a response header means the upstream answered and then
    # stalled, which is a genuine fault, and still alerts
    ("nginx", re.compile(
        r"(?:connect\(\) failed \(111: Connection refused\)"
        r"|upstream timed out \(110: Operation timed out\))"
        r" while connecting to upstream"
    )),
    # oauth2-proxy echoes the upstream's HTML error body into its log, so a single 504
    # arrives as one alert per line of markup. The underlying event is the nginx pair
    # above; these lines carry no information of their own
    ("oauth2-proxy", re.compile(
        r"^\s*(?:<!DOCTYPE|</?(?:html|head|body|title|center|hr|h1|pre)\b)", re.I
    )),

    # NOT ignored, though both also fire during a restart: oauth2-proxy's "Failed to
    # initialise OAuth2 Proxy" and mcp-server's "Error validating user API token via
    # chat backend". Both mean nobody can log in, and neither is covered by anything
    # else in this monitor — the health checks call ClusterIP URLs directly and so
    # never traverse nginx or oauth2-proxy, and no check watches pod restart counts.
    # A restart makes them noisy once; silencing them would make a real outage silent.
]

# dropped only while CELLXGENE_LIVE is not "true" (the monitor's CELLxGENE switch). results-api
# logs these every 15 minutes (refresh) and on every start (initial load) until the first
# release exists. "still serving none" is not specific to that period: a pod that restarts
# while the release is unreadable also serves none, so once live these must alert.
_PRELAUNCH_IGNORE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("results-api", re.compile(r"cell-type expression: refresh failed, still serving none\b")),
    ("results-api", re.compile(r"cell-type expression: initial release load failed:")),
]

# GKE's logging agent tags everything a container writes to stderr as severity=ERROR
# regardless of content, so the entry severity is meaningless for the many services that
# log normally to stderr (uvicorn, postgres, batch scripts). Recover the level the app
# itself reported from the message text and alert on that instead.
_LEVEL_PATTERNS = [
    # python logging / uvicorn: "INFO:     Application startup complete."
    re.compile(r"^\s*(?P<level>DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\b[: ]"),
    # nginx: "2026/07/12 17:34:56 [error] 30#30: *2480 ..."
    re.compile(r"\[(?P<level>debug|info|notice|warn|error|crit|alert|emerg)\]"),
    # postgres: "2026-07-12 15:51:32.554 UTC [27] LOG:  checkpoint complete: ..."
    re.compile(
        r"\[\d+\]\s+(?P<level>DEBUG[1-5]?|LOG|INFO|NOTICE|WARNING|ERROR|FATAL|PANIC"
        r"|STATEMENT|DETAIL|HINT|CONTEXT):"
    ),
]

_LEVEL_RANK = {
    "DEBUG": 10,
    "INFO": 20, "LOG": 20, "NOTICE": 20,
    "STATEMENT": 20, "DETAIL": 20, "HINT": 20, "CONTEXT": 20,
    "WARN": 30, "WARNING": 30,
    "ERROR": 40, "CRIT": 40, "CRITICAL": 40,
    "ALERT": 50, "EMERG": 50, "EMERGENCY": 50, "FATAL": 50, "PANIC": 50,
}
_MIN_ALERT_RANK = _LEVEL_RANK["WARNING"]


def _should_ignore(container: str, message: str) -> bool:
    patterns = _IGNORE_PATTERNS
    if os.environ.get("CELLXGENE_LIVE", "false").lower() != "true":
        patterns = patterns + _PRELAUNCH_IGNORE_PATTERNS
    return any(c == container and p.search(message) for c, p in patterns)


def _embedded_level(message: str) -> str | None:
    """The log level the application itself reported, if the message carries one."""
    for pattern in _LEVEL_PATTERNS:
        match = pattern.search(message)
        if match:
            return match.group("level").upper().rstrip("12345")
    return None


def _effective_severity(message: str, gcp_severity: str | None) -> str:
    """The app's own level, falling back to GCP's when the message carries none."""
    return _embedded_level(message) or gcp_severity or "WARNING"


def _below_threshold(severity: str) -> bool:
    """True when the level is known to be below WARNING. Unknown levels alert (fail open)."""
    rank = _LEVEL_RANK.get(severity)
    return rank is not None and rank < _MIN_ALERT_RANK


def _normalize_message(msg: str) -> str:
    """Strip volatile tokens so semantically identical messages produce the same hash."""
    for pattern in _NORMALIZE_PATTERNS:
        msg = pattern.sub("", msg)
    return re.sub(r"\s+", " ", msg).strip()


def _dedup_key(container: str, message: str) -> str:
    normalized = _normalize_message(message)
    return hashlib.sha256(f"{container}|{normalized}".encode()).hexdigest()


class LogAlerter:
    """Queries Cloud Logging for warnings/errors and returns deduplicated, grouped alerts."""

    def __init__(self):
        self.project = os.environ["GCP_PROJECT"]
        self.namespace = os.environ.get("K8S_NAMESPACE", "genetics")
        # a GCP project can host more than one cluster running this suite (prod + staging), and
        # both use the `genetics` namespace — without this each would alert on the other's logs
        self.cluster = os.environ.get("K8S_CLUSTER", "")
        # default matches the CronJob's daily schedule, so a deployment that omits the env var
        # still covers the whole interval rather than silently skipping 16h of logs
        self.lookback_hours = int(os.environ.get("ALERT_LOOKBACK_HOURS", "24"))
        self.dedup_ttl_hours = int(os.environ.get("ALERT_DEDUP_TTL_HOURS", "24"))
        self.db_path = os.environ.get("MONITOR_DB_PATH", "/tmp/monitor.db")

        self._init_db()
        self.client = cloud_logging.Client(project=self.project)

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS seen_alerts (
                dedup_key TEXT PRIMARY KEY,
                first_seen REAL NOT NULL
            )"""
        )
        conn.commit()
        conn.close()

    def _cleanup_expired(self):
        cutoff = time.time() - self.dedup_ttl_hours * 3600
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM seen_alerts WHERE first_seen < ?", (cutoff,))
        conn.commit()
        conn.close()

    def _is_new(self, key: str) -> bool:
        """Read-only: the key is committed by mark_seen, and only once the report is out."""
        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            "SELECT 1 FROM seen_alerts WHERE dedup_key = ?", (key,)
        ).fetchone()
        conn.close()
        return row is None

    def mark_seen(self, results: list[ServiceAlerts]) -> None:
        """Commit the dedup keys of alerts that have been delivered.

        Called by the sender after a successful post, never at read time: a key committed
        before the send turns a failed delivery into a retry that reports "No new alerts".
        """
        now = time.time()
        rows = [(a.dedup_key, now) for sa in results for a in sa.alerts if a.dedup_key]
        if not rows:
            return
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT OR IGNORE INTO seen_alerts (dedup_key, first_seen) VALUES (?, ?)", rows
        )
        conn.commit()
        conn.close()

    def _query_logs(self) -> list[dict]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.lookback_hours)
        timestamp_str = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")

        cluster_clause = (
            f' AND resource.labels.cluster_name="{self.cluster}"' if self.cluster else ""
        )
        log_filter = (
            f'resource.type="k8s_container"'
            f' AND resource.labels.namespace_name="{self.namespace}"'
            f'{cluster_clause}'
            f' AND severity >= "WARNING"'
            f' AND timestamp >= "{timestamp_str}"'
        )

        entries = []
        dropped = 0
        for entry in self.client.list_entries(
            filter_=log_filter,
            order_by=cloud_logging.ASCENDING,
            page_size=1000,
        ):
            container = (
                entry.resource.labels.get("container_name", "unknown")
                if entry.resource and entry.resource.labels
                else "unknown"
            )
            payload = entry.payload
            if isinstance(payload, dict):
                message = payload.get("message", str(payload))
            elif isinstance(payload, str):
                message = payload
            else:
                message = str(payload)

            # blank lines carry no signal but still arrive tagged ERROR, because GKE's
            # agent severity-tags by stream rather than by content (see _LEVEL_PATTERNS)
            if not message.strip():
                dropped += 1
                continue

            if _should_ignore(container, message):
                dropped += 1
                continue

            severity = _effective_severity(message, entry.severity)
            if _below_threshold(severity):
                dropped += 1
                continue

            entries.append({
                "container": container,
                "message": message,
                "severity": severity,
                "timestamp": (
                    entry.timestamp.isoformat() if entry.timestamp else timestamp_str
                ),
            })

        if dropped:
            logger.info(
                "dropped %d non-alerting log entries (ignored or below WARNING once "
                "reclassified from the message text)", dropped
            )

        return entries

    def check(self) -> list[ServiceAlerts]:
        """Query logs, deduplicate, group by service, and return new alerts.

        Nothing is marked seen here; the caller does that with mark_seen once delivered.
        """
        self._cleanup_expired()

        raw_entries = self._query_logs()

        # group by (container, dedup_key) and count occurrences, keeping only new alerts
        grouped: dict[str, dict[str, dict]] = {}  # container -> {dedup_key -> info}

        for entry in raw_entries:
            key = _dedup_key(entry["container"], entry["message"])
            container = entry["container"]

            if container not in grouped:
                grouped[container] = {}

            if key in grouped[container]:
                grouped[container][key]["count"] += 1
            else:
                grouped[container][key] = {
                    "message": entry["message"],
                    "severity": entry["severity"],
                    "count": 1,
                    "first_seen": entry["timestamp"],
                    "dedup_key": key,
                }

        # filter to only new (not previously seen) alerts
        results: list[ServiceAlerts] = []
        for container in sorted(grouped):
            service_alerts = ServiceAlerts(service=container)
            for info in grouped[container].values():
                if self._is_new(info["dedup_key"]):
                    service_alerts.alerts.append(
                        AlertEntry(
                            message=info["message"],
                            severity=info["severity"],
                            count=info["count"],
                            first_seen=info["first_seen"],
                            dedup_key=info["dedup_key"],
                        )
                    )
            if service_alerts.alerts:
                results.append(service_alerts)

        return results
