"""Admission control: does a job that needs N GB fit right now?"""
from __future__ import annotations

import dataclasses
import fcntl
import math
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from .config import GovernorConfig
from .policy import CRITICAL, evaluate_zone, is_storm_sample, kernel_pressure_level
from .probes import read_vm_telemetry
from .signals import outstanding_reservations, start_time_for_record
from .state import atomic_write_json

REFUSE = "refuse"
RUN = "run"
ON_TIMEOUT = (REFUSE, RUN)

#: Give up early when this many samples in a row cannot be read.
MAX_BLIND_SAMPLES = 3


@dataclass(frozen=True)
class Admission:
    """The outcome of one admission request. Truthy when the job may start."""

    admitted: bool
    reason: str
    need_gb: float
    committed_gb: float
    reserved_gb: float
    projected_gb: float
    limit_gb: float
    zone: str
    waited_sec: float = 0.0
    #: Admitted only because the caller asked to run after the wait ended.
    forced: bool = False

    def __bool__(self) -> bool:
        return self.admitted

    def as_dict(self) -> dict[str, Any]:
        return {key: round(value, 2) if isinstance(value, float) else value
                for key, value in dataclasses.asdict(self).items()}


def check_need_gb(need_gb: float) -> float:
    """Reject requests that no comparison could answer (NaN, negative)."""
    value = float(need_gb)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"need_gb must be a finite number >= 0, got {need_gb!r}")
    return value


def evaluate_admission(need_gb: float, metrics: dict[str, Any], cfg: GovernorConfig,
                       reserved_gb: float = 0.0) -> Admission:
    """Decide on one sample: committed + reserved + needed must fit the pool."""
    need = check_need_gb(need_gb)
    limit = cfg.effective_pool_gb
    valid = bool(metrics.get("telemetry_valid"))
    committed = float(metrics.get("effective_committed_gb", 0.0))
    projected = committed + reserved_gb + need
    zone = evaluate_zone(metrics, cfg)
    if need > limit:
        reason = "exceeds_pool"
    elif not valid:
        reason = "telemetry_unavailable"
    elif zone in {"ORANGE_PAUSE", "RED_KILL"} or kernel_pressure_level(metrics) >= CRITICAL:
        reason = "pressure"
    elif is_storm_sample(metrics, cfg):
        reason = "swap_storm"
    elif projected > limit:
        reason = "over_limit"
    else:
        reason = "fits"
    return Admission(reason == "fits", reason, need, committed, float(reserved_gb),
                     projected, limit, zone)


@contextmanager
def _admission_lock(cfg: GovernorConfig, timeout: float = 30.0) -> Iterator[bool]:
    """Serialise "measure, then reserve" between concurrent governed-runs."""
    cfg.ensure_state_dir()
    fd = os.open(cfg.path("admission.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + timeout
        held = False
        while not held:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield held
    finally:
        os.close(fd)


def _reserve(lease: Path, need_gb: float) -> bool:
    """Hold the memory until the command itself is running."""
    return atomic_write_json(lease, {
        "pid": os.getpid(), "pgid": os.getpgrp(), "need_gb": need_gb,
        "start_time": start_time_for_record(os.getpid()), "started_at": time.time(),
        "role": "pending"})


def admit(need_gb: float, cfg: GovernorConfig, wait_sec: Optional[float] = None,
          on_timeout: str = REFUSE, lease: Optional[Path] = None,
          on_wait: Optional[Callable[[Admission], None]] = None) -> Admission:
    """Wait up to ``wait_sec`` for ``need_gb`` to fit.

    When the wait ends, ``on_timeout`` decides: ``"refuse"`` (default) or
    ``"run"``. A request that can never fit, or telemetry that cannot be read,
    is settled at once instead of after the full wait. ``lease`` names a file
    in which the memory is reserved before the decision is returned.
    """
    need = check_need_gb(need_gb)
    if on_timeout not in ON_TIMEOUT:
        raise ValueError(f"on_timeout must be one of {ON_TIMEOUT}, got {on_timeout!r}")
    budget = cfg.admission_wait_sec if wait_sec is None else max(0.0, float(wait_sec))
    started = time.monotonic()
    blind = 0
    announced = False
    while True:
        with _admission_lock(cfg) as held:
            metrics = read_vm_telemetry(0.3, cfg=cfg)
            decision = evaluate_admission(need, metrics, cfg, outstanding_reservations(cfg))
            if decision.admitted and not held:
                decision = dataclasses.replace(decision, admitted=False, reason="busy")
            if decision.admitted and lease is not None and not _reserve(lease, need):
                decision = dataclasses.replace(decision, admitted=False, reason="state_unwritable")
        waited = time.monotonic() - started
        decision = dataclasses.replace(decision, waited_sec=waited)
        if decision.admitted:
            return decision
        blind = blind + 1 if decision.reason == "telemetry_unavailable" else 0
        hopeless = decision.reason == "exceeds_pool" or blind >= MAX_BLIND_SAMPLES
        if hopeless or waited >= budget:
            if on_timeout == RUN:
                if lease is not None:
                    _reserve(lease, need)
                return dataclasses.replace(decision, admitted=True, forced=True)
            return decision
        if on_wait is not None and not announced:
            announced = True
            on_wait(decision)
        time.sleep(min(max(0.05, cfg.admission_poll_sec), max(0.05, budget - waited)))
