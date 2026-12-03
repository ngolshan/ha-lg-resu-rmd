"""Work out which inverter (or other battery device) a RESU is wired to.

A RESU battery and the hybrid inverter it is attached to report the *same*
state of charge, because it is the same physical pack. This module is brand
agnostic: it never looks at which integration produced an entity, only at
whether it behaves like the same battery.

``SocLinkLearner`` watches SoC over time. A single snapshot is not enough:
packs in one system can sit at near-identical SoC for hours (and a full pack
and a door sensor both read 100 %). Over time the sibling packs drift apart
while the true match keeps tracking. Readings are compared at the candidate's
own report time, so an inverter that polls every few minutes isn't penalised
for lag.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import re

from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_FRIENDLY_NAME, PERCENTAGE
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN

_SOC_NAME = re.compile(r"state[ _]of[ _]charge|(?:^|[ _.])soc(?:$|[ _])", re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    """A battery-percentage entity that could be this battery's inverter."""

    entity_id: str
    value: float
    reported: datetime


def _is_soc_like(state: State) -> bool:
    if state.attributes.get(ATTR_DEVICE_CLASS) == "battery":
        return True
    # Some inverter integrations publish SoC as a plain % sensor.
    name = state.attributes.get(ATTR_FRIENDLY_NAME) or ""
    return bool(_SOC_NAME.search(state.entity_id) or _SOC_NAME.search(name))


def soc_candidates(hass: HomeAssistant) -> dict[str, Candidate]:
    """Every sensor that looks like a battery state of charge, minus the noise.

    Excluded: this integration's own sensors (other RESUs), and anything on a
    device that also has a location tracker (phones, cars, tags) — portable
    batteries are never a home battery's inverter.
    """
    ent_reg = er.async_get(hass)
    tracked_devices = {
        e.device_id
        for e in ent_reg.entities.values()
        if e.domain == "device_tracker" and e.device_id
    }
    out: dict[str, Candidate] = {}
    for state in hass.states.async_all("sensor"):
        if state.attributes.get("unit_of_measurement") != PERCENTAGE:
            continue
        entry = ent_reg.async_get(state.entity_id)
        if entry is not None and (
            entry.platform == DOMAIN or entry.device_id in tracked_devices
        ):
            continue
        if not _is_soc_like(state):
            continue
        try:
            value = float(state.state)
        except TypeError, ValueError:
            continue
        if not 0.0 <= value <= 100.0:
            continue
        reported = getattr(state, "last_reported", None) or state.last_updated
        out[state.entity_id] = Candidate(state.entity_id, value, reported)
    return out


def rank_candidates(
    hass: HomeAssistant, reference_soc: float
) -> list[tuple[float, str]]:
    """Candidates sorted by SoC distance from ``reference_soc``."""
    return sorted(
        (abs(c.value - reference_soc), eid) for eid, c in soc_candidates(hass).items()
    )


class SocLinkLearner:
    """Find the one candidate whose SoC tracks this battery's over time.

    Each candidate reading is compared with the range this battery's SoC covered
    within ``max_skew_s`` of when the candidate reported it. A
    candidate "tracks" when every comparison is within tolerance; the tolerance
    is wider for candidates that only ever report whole percentages.

    A link is proposed only once this battery's SoC has moved at least
    ``min_travel`` (so the comparison spans real change), exactly one candidate
    tracks with at least ``min_comparisons`` readings, and every other candidate
    with that much history has been seen to diverge.
    """

    def __init__(
        self,
        *,
        min_travel: float = 2.0,
        min_comparisons: int = 6,
        tolerance: float = 0.3,
        integer_tolerance: float = 0.8,
        max_skew_s: float = 90.0,
        history_s: float = 3600.0,
    ) -> None:
        self._min_travel = min_travel
        self._min_comparisons = min_comparisons
        self._tol = tolerance
        self._int_tol = integer_tolerance
        self._max_skew = max_skew_s
        self._history_s = history_s
        self._own: deque[tuple[float, float]] = deque()  # (timestamp, soc)
        self._lo: float | None = None
        self._hi: float | None = None
        self._last_seen: dict[str, float] = {}
        self._max_dev: dict[str, float] = {}
        self._count: dict[str, int] = {}
        self._fractional: set[str] = set()

    def _own_range(self, ts: float) -> tuple[float, float] | None:
        """Min/max of this battery's SoC within ``max_skew_s`` of ``ts``."""
        times = [t for t, _ in self._own]
        lo_i = bisect_left(times, ts - self._max_skew)
        hi_i = bisect_left(times, ts + self._max_skew + 1e-9)
        window = [soc for _, soc in list(self._own)[lo_i:hi_i]]
        if not window:
            return None
        return min(window), max(window)

    def observe(
        self, now: datetime, own_soc: float, candidates: dict[str, Candidate]
    ) -> str | None:
        """Record one poll; return the learned entity_id once it is unambiguous."""
        ts = now.timestamp()
        self._own.append((ts, own_soc))
        while self._own and ts - self._own[0][0] > self._history_s:
            self._own.popleft()
        self._lo = own_soc if self._lo is None else min(self._lo, own_soc)
        self._hi = own_soc if self._hi is None else max(self._hi, own_soc)

        for eid, cand in candidates.items():
            rts = cand.reported.timestamp()
            if self._last_seen.get(eid) == rts:
                continue  # no new reading from this candidate
            window = self._own_range(rts)
            if window is None:
                continue
            self._last_seen[eid] = rts
            self._count[eid] = self._count.get(eid, 0) + 1
            # Distance from the SoC range this battery covered around that
            # moment: absorbs report lag on either side during fast (dis)charge.
            dev = max(0.0, window[0] - cand.value, cand.value - window[1])
            self._max_dev[eid] = max(self._max_dev.get(eid, 0.0), dev)
            if cand.value != round(cand.value):
                self._fractional.add(eid)

        if self._hi - self._lo < self._min_travel:
            return None
        mature = {e for e, n in self._count.items() if n >= self._min_comparisons}
        tracking = [e for e in mature if self._max_dev[e] <= self._tolerance_for(e)]
        if len(tracking) != 1:
            return None
        return tracking[0]

    def _tolerance_for(self, entity_id: str) -> float:
        return self._tol if entity_id in self._fractional else self._int_tol
