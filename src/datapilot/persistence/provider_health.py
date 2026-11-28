"""Small cross-process health window and admission leases, separate from the Run ledger."""

from contextlib import contextmanager
from dataclasses import dataclass
from math import ceil
from urllib.parse import urlsplit
from uuid import uuid4

from datapilot.ingestion.common import digest
from datapilot.persistence.backend import execute, json_value

FAILURES = frozenset(
    {
        "auth",
        "rate_limited",
        "timeout",
        "provider_5xx",
        "network",
        "connect",
        "dns",
        "tls",
        "invalid_response",
    }
)


@dataclass(frozen=True)
class HealthPermit:
    key: str
    id: str
    probe: bool


class HealthWindow:
    def __init__(self, policy, state, now):
        self.policy, self.state, self.now = policy, state, now
        since = now - policy.window_seconds * 1000
        state["samples"] = [s for s in state["samples"] if s[0] > since][-policy.max_samples :]
        state["probes"] = [p for p in state["probes"] if p[0] > since]
        for id_, lease in list(state["leases"].items()):
            if lease["expires"] <= now:
                del state["leases"][id_]
                if lease["half_open"] and lease["open_until"] == state["open_until"]:
                    self.open(state["reason"])

    def open(self, reason):
        self.state["open_until"] = self.now + self.policy.cooldown_seconds * 1000
        self.state["reason"] = reason

    @property
    def phase(self):
        until = self.state["open_until"]
        if until > self.now:
            return "open"
        return "half_open" if until else "closed"

    def claim(self, id_, timeout_ms, probe_tokens):
        state, phase = self.state, self.phase
        deny = "auth" if state["reason"] == "auth" else phase
        if phase == "open" or (phase == "half_open" and state["leases"]):
            return False, deny
        if len(state["leases"]) >= self.policy.max_in_flight:
            return False, "busy"
        probe = phase == "half_open" and probe_tokens is not None
        if probe:
            if len(state["probes"]) >= self.policy.probe_calls or (
                sum(item[2] for item in state["probes"]) + probe_tokens > self.policy.probe_tokens
            ):
                return False, "auth" if deny == "auth" else "probe_budget"
            state["probes"].append([self.now, id_, probe_tokens, False])
        state["leases"][id_] = {
            "expires": self.now + timeout_ms + 5000,
            "half_open": phase == "half_open",
            "open_until": state["open_until"],
        }
        return True, probe

    def finish(self, id_, outcome, elapsed_ms, actual):
        state = self.state
        lease = state["leases"].pop(id_, None)
        if lease is None:
            return
        for probe in state["probes"]:
            if probe[1] == id_ and type(actual) is int and actual >= 0:
                probe[2:] = [actual, True]
        if outcome is None:
            # This permit was acquired before a failed local admission and never dispatched.
            state["probes"] = [p for p in state["probes"] if p[1] != id_]
            return
        state["samples"].append([self.now, outcome, round(max(0, elapsed_ms), 3)])
        state["samples"] = state["samples"][-self.policy.max_samples :]
        if outcome == "auth":
            self.open("auth")
        elif lease["half_open"] and lease["open_until"] == state["open_until"]:
            if outcome == "success":
                state["open_until"], state["reason"] = 0, None
                state["samples"] = state["samples"][-1:]
            else:
                self.open(state["reason"])
        elif self.phase == "closed":
            decided = [s[1] for s in state["samples"] if s[1] in FAILURES or s[1] == "success"]
            failures = sum(s in FAILURES for s in decided)
            if len(
                decided
            ) >= self.policy.min_samples and failures * 100 >= self.policy.failure_percent * len(
                decided
            ):
                self.open("health")

    def snapshot(self):
        samples = self.state["samples"]
        latency = sorted(s[2] for s in samples)
        failures = sum(s[1] in FAILURES for s in samples)
        attributed = failures + sum(s[1] == "success" for s in samples)
        rate_limited = sum(s[1] == "rate_limited" for s in samples)
        timeouts = sum(s[1] == "timeout" for s in samples)
        return {
            "state": self.phase,
            "reason": self.state["reason"],
            "open_until_ms": self.state["open_until"],
            "window_seconds": self.policy.window_seconds,
            "first_sample_ms": samples[0][0] if samples else None,
            "latest": samples[-1] if samples else None,
            "sample_count": len(samples),
            "attributed_samples": attributed,
            "failure_count": failures,
            "failure_rate": failures / attributed if attributed else None,
            "rate_limited_count": rate_limited,
            "rate_limited_rate": rate_limited / attributed if attributed else None,
            "timeout_count": timeouts,
            "timeout_rate": timeouts / attributed if attributed else None,
            "p50_ms": latency[ceil(len(latency) * 0.50) - 1] if latency else None,
            "p95_ms": latency[ceil(len(latency) * 0.95) - 1] if latency else None,
            "in_flight": len(self.state["leases"]),
            "probe_calls": len(self.state["probes"]),
            "probe_tokens": sum(p[2] for p in self.state["probes"]),
            "probe_usage_complete": all(p[3] for p in self.state["probes"]),
        }


class ProviderHealth:
    def __init__(self, backend, policy):
        self.backend, self.policy = backend, policy

    def key(self, profile):
        return digest(
            {
                "owner": self.backend.owner,
                "policy": self.policy.model_dump(mode="json"),
                "provider": profile.provider,
                "model": profile.model,
                "alias": profile.endpoint_alias,
                "endpoint": profile.binding()["endpoint_sha256"],
            }
        )

    @contextmanager
    def window(self, key):
        initial = {"samples": [], "probes": [], "leases": {}, "open_until": 0, "reason": None}
        with self.backend.engine.begin() as conn:
            execute(
                conn,
                "INSERT INTO execution.provider_health (health_key,state) "
                "VALUES (:k,CAST(:s AS jsonb)) ON CONFLICT DO NOTHING",
                k=key,
                s=json_value(initial),
            )
            row = execute(
                conn,
                "SELECT state FROM execution.provider_health WHERE health_key=:k FOR UPDATE",
                k=key,
            ).scalar_one()
            now = execute(
                conn, "SELECT (extract(epoch FROM clock_timestamp())*1000)::bigint"
            ).scalar_one()
            yield HealthWindow(self.policy, row, now)
            execute(
                conn,
                "UPDATE execution.provider_health SET state=CAST(:s AS jsonb) WHERE health_key=:k",
                k=key,
                s=json_value(row),
            )

    def claim(self, profile, timeout_ms, probe_tokens):
        url = urlsplit(profile.endpoint.get_secret_value())
        loopback = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        if not loopback or not self.policy.probe_calls:
            probe_tokens = None
        key, id_ = self.key(profile), uuid4().hex
        with self.window(key) as window:
            allowed, detail = window.claim(id_, timeout_ms, probe_tokens)
        return (HealthPermit(key, id_, detail), None) if allowed else (None, detail)

    def finish(self, permit, outcome=None, elapsed_ms=0, actual=None):
        with self.window(permit.key) as window:
            window.finish(permit.id, outcome, elapsed_ms, actual)

    def snapshot(self, profile):
        with self.window(self.key(profile)) as window:
            return window.snapshot()
