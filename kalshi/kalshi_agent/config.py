"""All tunable thresholds live here. Override any field via Config.from_dict({...})."""
from dataclasses import asdict, dataclass, fields

BASE_URL = "https://external-api.kalshi.com/trade-api/v2"


@dataclass
class Config:
    base_url: str = BASE_URL
    exclude_categories: tuple = ("Sports",)  # series-level category, exact match
    max_days_to_close: float = 180.0         # keep markets closing within this many days
    min_volume: float = 100.0                # lifetime contracts traded (volume_fp)
    depth_n: int = 20                        # order-book levels kept per side; 0 = all
    snapshot_interval_min: float = 5.0
    request_interval_s: float = 0.06         # client-side throttle, ~16 req/s (Basic tier allows ~20)
    max_retries: int = 6
    request_timeout_s: float = 30.0          # per HTTP request; the live recorder uses a short one

    @classmethod
    def from_dict(cls, d=None):
        d = dict(d or {})
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown config keys: {sorted(unknown)}")
        if "exclude_categories" in d:
            d["exclude_categories"] = tuple(d["exclude_categories"])
        return cls(**d)

    def to_dict(self):
        out = asdict(self)
        out["exclude_categories"] = list(self.exclude_categories)
        return out
