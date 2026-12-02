"""Universe filters. Each stage records how many markets survive it (the data-layer funnel)."""
from datetime import datetime, timedelta, timezone


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _volume(m):
    try:
        return float(m.get("volume_fp") or 0)
    except ValueError:
        return 0.0


def apply_filters(rows, cfg, now=None):
    """rows: list of (market, event, series). Returns (kept_rows, funnel)."""
    now = now or datetime.now(timezone.utc)
    horizon = now + timedelta(days=cfg.max_days_to_close)
    excluded = set(cfg.exclude_categories)

    def category(row):
        _, event, series = row
        return (series or {}).get("category") or event.get("category")

    def closes_in_window(row):
        t = parse_ts(row[0].get("close_time"))
        return t is not None and now <= t <= horizon

    stages = [
        ("status_active", lambda r: r[0].get("status") == "active"),
        (f"exclude_{'_'.join(sorted(excluded)) or 'none'}", lambda r: category(r) not in excluded),
        (f"close_within_{cfg.max_days_to_close:g}d", closes_in_window),
        (f"volume_ge_{cfg.min_volume:g}", lambda r: _volume(r[0]) >= cfg.min_volume),
    ]
    funnel = [{"stage": "all_markets_in_open_events", "remaining": len(rows)}]
    for name, keep in stages:
        rows = [r for r in rows if keep(r)]
        funnel.append({"stage": name, "remaining": len(rows)})
    return rows, funnel
