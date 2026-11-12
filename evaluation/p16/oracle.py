"""Independent event labels. No DataPilot code, thresholds, detector or model calls."""

from datetime import date, timedelta

READY_INCIDENTS = {"shock", "drift"}
NORMAL = {"normal", "season"}


def rows(spec, split):
    start = date.fromisoformat(spec["clock_start"])
    earlier = {}
    for raw in spec[split]:
        if "repeat" in raw:
            original = earlier[raw["repeat"]]
            yield {**original, "id": raw["id"], "repeat": raw["repeat"], "week": raw["week"]}
            continue
        row = {
            **raw,
            "end": (start + timedelta(weeks=raw.get("window_week", raw["week"]))).isoformat(),
        }
        row["version"] = row.get("version", 1)
        row["scope"] = row.get("scope", row["id"])
        earlier[row["id"]] = row
        yield row


def label(row):
    if row.get("repeat"):
        return {"eligible": False, "incident": None, "required_quality": "duplicate"}
    quality = row.get("quality")
    if quality:
        state = (
            "unavailable"
            if quality in {"stale", "scope_denied", "unapproved_definition"}
            else "insufficient"
        )
        return {"eligible": False, "incident": None, "required_quality": state}
    pattern = row["pattern"]
    if pattern not in READY_INCIDENTS | NORMAL:
        raise ValueError("Missing independent business annotation")
    return {"eligible": True, "incident": pattern in READY_INCIDENTS, "required_quality": None}


def delivery_oracle(row, truth, *, recent_expected):
    if not truth["incident"]:
        return False
    if row.get("policy") in {"disabled", "background_required"}:
        return False
    return recent_expected < 5


def gold(spec, split):
    expected = []
    delivered_per_week = {}
    for row in rows(spec, split):
        truth = label(row)
        count = delivered_per_week.get(row["week"], 0)
        notification = delivery_oracle(row, truth, recent_expected=count)
        if notification:
            delivered_per_week[row["week"]] = count + 1
        expected.append({"id": row["id"], **truth, "notification": notification})
    return expected
