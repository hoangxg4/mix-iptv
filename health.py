"""Exponential-moving-average stream health scoring and link ranking.

Adapted from dearbulut/iptv (src/health/scoring.ts, src/aggregate/merge.ts):
blocked (401/403/429/451) is ignored by EMA and never retires a link;
offline/error = 0, timeout = 20, online = 100, new = 50;
retired = consecutive failures >= 10 and score < 5.
"""

import json
import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

ALPHA = 0.3
NEW_SCORE = 50.0
OUTCOME_VALUE = {
    'online': 100.0,
    'timeout': 20.0,
    'offline': 0.0,
    'error': 0.0,
    'blocked': None,
}
BLOCKED_STATUSES = frozenset((401, 403, 429, 451))
FATAL_STATUSES = frozenset((404, 410, 460, 502, 521))


@dataclass
class HealthRecord:
    score: float = NEW_SCORE
    checks: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    last_status: str = ''
    history: list = field(default_factory=list)

    def to_dict(self):
        return {
            's': round(self.score, 2),
            'c': self.checks,
            'f': self.failures,
            'cf': self.consecutive_failures,
            'ls': self.last_status,
            'h': self.history,
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            return cls()
        try:
            return cls(
                score=float(data.get('s', NEW_SCORE)),
                checks=int(data.get('c', 0)),
                failures=int(data.get('f', 0)),
                consecutive_failures=int(data.get('cf', 0)),
                last_status=str(data.get('ls', '')),
                history=list(data.get('h', [])),
            )
        except (TypeError, ValueError):
            return cls()


def classify_status(status, body_valid=True):
    """Map an HTTP status + optional HLS-body check to a health outcome."""
    if 200 <= status < 300:
        return 'online' if body_valid else 'error'
    if status in BLOCKED_STATUSES:
        return 'blocked'
    if status in FATAL_STATUSES or status >= 500:
        return 'offline'
    return 'error'


def ema_score(previous, value, alpha=ALPHA):
    """Update an EMA health score; None (blocked) leaves the score unchanged."""
    if value is None:
        return previous
    return alpha * value + (1 - alpha) * previous


class HealthStore:
    def __init__(self, path=None, alpha=ALPHA, history_size=30,
                 retire_after_failures=10, min_score=5.0):
        self.path = path
        self.alpha = alpha
        self.history_size = history_size
        self.retire_after_failures = retire_after_failures
        self.min_score = min_score
        self.records = {}
        self.load()

    def load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.records = {u: HealthRecord.from_dict(r) for u, r in data.items()}
        except (OSError, ValueError):
            self.records = {}

    def save(self):
        if not self.path:
            return
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f'{self.path}.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({u: r.to_dict() for u, r in self.records.items()},
                      f, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp, self.path)

    def record(self, url, outcome):
        rec = self.records.get(url)
        if rec is None:
            rec = HealthRecord()
            self.records[url] = rec
        value = OUTCOME_VALUE.get(outcome, 0.0)
        rec.score = ema_score(rec.score, value, self.alpha)
        rec.checks += 1
        rec.last_status = outcome
        if outcome == 'online':
            rec.consecutive_failures = 0
        else:
            rec.failures += 1
            rec.consecutive_failures += 1
        if value is not None and self.history_size > 0:
            rec.history.append(int(value))
            if len(rec.history) > self.history_size:
                del rec.history[:len(rec.history) - self.history_size]
        return rec

    def score(self, url):
        rec = self.records.get(url)
        return rec.score if rec else NEW_SCORE

    def is_retired(self, url):
        rec = self.records.get(url)
        return bool(rec and rec.consecutive_failures >= self.retire_after_failures
                    and rec.score < self.min_score)

    def uptime_ratio(self, url):
        rec = self.records.get(url)
        if not rec or not rec.history:
            return None
        return sum(1 for v in rec.history if v >= 100) / len(rec.history)

    def rank(self, url, latency_ms=None, quality=0, trust=0.0,
             has_referrer=False, has_user_agent=False):
        """Rank a stream link (higher is better), following dearbulut rankStream."""
        score = self.score(url)
        quality_pts = min(1.0, max(0, quality) / 1080.0) * 25.0
        health_pts = (score / 100.0) * 55.0 + 12.0
        if score >= 100:
            health_pts += 8.0
        elif score < 5:
            health_pts -= 25.0
        elif score < 40:
            health_pts -= 10.0
        latency_pts = max(0.0, 8.0 - (latency_ms or 0) / 500.0)
        path = urlparse(url).path.lower()
        stream_pts = 10.0 if path.endswith(('.m3u8', '.mpd', '.ts', '.smil')) else 0.0
        return quality_pts + health_pts + latency_pts + trust * 12.0 + stream_pts

    def sorted_urls(self, urls, **kwargs):
        """Return URLs sorted by descending health rank (stable for ties)."""
        return sorted(urls, key=lambda u: self.rank(u, **kwargs), reverse=True)
