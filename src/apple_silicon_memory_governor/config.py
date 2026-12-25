"""Configuration for the Apple Silicon memory governor.

Defaults are derived from the memory and swap space of the machine. The
reference point is a 128 GB Mac, where the 0.1.1 numbers were used; those
numbers are reproduced exactly there. ``docs/THRESHOLDS.md`` explains each rule.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, FrozenSet, Mapping, Optional

# The 128 GB reference machine (the constants hard-coded up to 0.1.1).
REFERENCE_RAM_GB = 128.0
REFERENCE_RESUME_SWAP_GB = 56.0
REFERENCE_PAUSE_SWAP_GB = 62.0
REFERENCE_KILL_SWAP_GB = 70.0
REFERENCE_WIRED_WARN_GB = 94.0
REFERENCE_EVICT_WIRED_GB = 102.0
REFERENCE_MIN_DISK_FREE_GB = 35.0
REFERENCE_MIN_WORKER_RSS_GB = 4.0
REFERENCE_CLIMB_SWAP_GB = 1.5

#: Below the reference size the pause line is this share of physical memory.
SMALL_MAC_PAUSE_RATIO = 0.75
#: Below the reference size the pause and kill lines are so close that a fast
#: climb crosses both before a pause can work, so a kill on swap waits this long.
SMALL_MAC_SWAP_KILL_DELAY_SEC = 20.0
#: Share of the swap space that can still be created that the lines may use.
USABLE_SWAP_SHARE = 0.9
#: A nearly full disk never lowers the lines below this share of their default.
DISK_LIMIT_FLOOR = 0.25

_DEFAULT_SEG = {"resume_seg_pct": 74.0, "pause_seg_pct": 82.0, "kill_seg_pct": 90.0}
_SEG_STEP = 8.0
_IMMEDIATE_KILL_SEG_PCT = 94.0


class ConfigError(ValueError):
    """A configuration value is unknown, unreadable or inconsistent."""


def _physical_memory_gb() -> float:
    """Return physical memory in GiB.

    Asked of the system directly: a subprocess can time out on a busy Mac, and
    a guessed size would move every line. Not knowing is an error.
    """
    try:
        size = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError):
        size = 0
    if size <= 0:
        raise ConfigError("cannot read the size of physical memory; set ASMG_PHYSICAL_MEMORY_GB")
    return size / 1024 ** 3


def derive_defaults(physical_gb: float,
                    available_swap_gb: Optional[float] = None) -> dict[str, Any]:
    """Derive every memory-dependent default for one machine.

    ``available_swap_gb`` is swap in use plus free space on the swap volume;
    ``None`` means "not limited by disk".
    """
    ram = float(physical_gb)
    kill_per_pause = REFERENCE_KILL_SWAP_GB / REFERENCE_PAUSE_SWAP_GB
    pause = min(REFERENCE_PAUSE_SWAP_GB, SMALL_MAC_PAUSE_RATIO * ram)
    reference_rules = pause >= REFERENCE_PAUSE_SWAP_GB
    extra = min(REFERENCE_PAUSE_SWAP_GB, ram * REFERENCE_PAUSE_SWAP_GB / REFERENCE_RAM_GB)
    if available_swap_gb is not None:
        usable = USABLE_SWAP_SHARE * max(0.0, float(available_swap_gb))
        kill = pause * kill_per_pause
        if usable < kill:
            pause = max(usable, DISK_LIMIT_FLOOR * kill) / kill_per_pause
            reference_rules = False
        extra = min(extra, usable)
    kill = pause * kill_per_pause
    return {
        "pause_swap_gb": round(pause, 2),
        "kill_swap_gb": round(kill, 2),
        "resume_swap_gb": round(pause * REFERENCE_RESUME_SWAP_GB / REFERENCE_PAUSE_SWAP_GB, 2),
        "pool_cap_gb": round(ram + extra, 2),
        "wired_warn_gb": round(ram * REFERENCE_WIRED_WARN_GB / REFERENCE_RAM_GB, 2),
        "evict_wired_gb": round(ram * REFERENCE_EVICT_WIRED_GB / REFERENCE_RAM_GB, 2),
        "min_disk_free_gb": round(min(REFERENCE_MIN_DISK_FREE_GB, max(10.0, kill / 2)), 2),
        "min_worker_rss_gb": round(min(REFERENCE_MIN_WORKER_RSS_GB, max(1.5, ram / 8)), 2),
        "pause_climb_swap_delta": REFERENCE_CLIMB_SWAP_GB if reference_rules else round(min(
            REFERENCE_CLIMB_SWAP_GB, max(0.25, ram * REFERENCE_CLIMB_SWAP_GB / REFERENCE_RAM_GB)), 2),
        "swap_needs_pressure": not reference_rules,
        "storm_pauses": not reference_rules,
        "swap_kill_delay_sec": 0.0 if reference_rules else SMALL_MAC_SWAP_KILL_DELAY_SEC,
    }


@dataclass
class GovernorConfig:
    """Runtime policy and persistence settings.

    Fields left at ``None`` are filled from :func:`derive_defaults`. Use
    :meth:`load` to also apply the config file and ``ASMG_*`` variables.
    """

    physical_memory_gb: float = field(default_factory=_physical_memory_gb)
    pool_cap_gb: Optional[float] = None
    state_dir: Path = field(default_factory=lambda: Path(
        os.environ.get(
            "ASMG_STATE_DIR",
            str(Path.home() / ".local/state/apple-silicon-memory-governor"),
        )
    ))
    pause_seg_pct: Optional[float] = None
    pause_swap_gb: Optional[float] = None
    kill_seg_pct: Optional[float] = None
    kill_swap_gb: Optional[float] = None
    resume_seg_pct: Optional[float] = None
    resume_swap_gb: Optional[float] = None
    immediate_kill_seg_pct: Optional[float] = None
    max_pause_sec: float = 180.0
    kill_cooldown_sec: float = 20.0
    resume_cooldown_sec: float = 5.0
    pause_cooldown_sec: float = 10.0
    term_grace_sec: float = 3.0
    #: Time a pause gets to work before the swap kill line counts.
    swap_kill_delay_sec: Optional[float] = None
    min_worker_rss_gb: Optional[float] = None
    pause_climb_seg_delta: float = 1.2
    pause_climb_swap_delta: Optional[float] = None
    min_disk_free_gb: Optional[float] = None
    wired_warn_gb: Optional[float] = None
    evict_wired_gb: Optional[float] = None
    thrash_swapins_per_sec: float = 3500.0
    storm_samples: int = 5
    #: Swap lines act only when the kernel also reports memory pressure.
    swap_needs_pressure: Optional[bool] = None
    #: A sustained swap-in storm may pause a worker (it never kills).
    storm_pauses: Optional[bool] = None
    admission_wait_sec: float = 1800.0
    admission_poll_sec: float = 5.0
    available_swap_gb: Optional[float] = None
    protected_basenames: FrozenSet[str] = field(default_factory=lambda: frozenset({
        "zsh", "bash", "sh", "dash", "ksh", "csh", "tcsh", "fish",
        "tmux", "screen", "ssh", "sshd", "launchd",
        "loginwindow", "windowserver", "caffeinate", "apple-silicon-memory-governor", "claude", "codex",
    }))
    protected_arg_substrings: tuple[str, ...] = (
        "/applications/", "/system/", "/usr/libexec/", "/usr/sbin/",
        "memory-governor", "language_server", "comfyui", "audio_worker",
    )
    lock_marker_paths: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        """Normalize paths, derive missing values and reject nonsense."""
        self.state_dir = Path(self.state_dir).expanduser()
        self._require_finite("physical_memory_gb", minimum=0.5)
        if self.available_swap_gb is not None:
            self._require_finite("available_swap_gb")
        given = {name for name in _NUMERIC_FIELDS if getattr(self, name) is not None}
        defaults = {**derive_defaults(self.physical_memory_gb, self.available_swap_gb), **_DEFAULT_SEG}
        for name, value in defaults.items():
            if getattr(self, name) is None:
                setattr(self, name, value)
        self._follow_overrides(given)
        if self.immediate_kill_seg_pct is None:
            self.immediate_kill_seg_pct = max(_IMMEDIATE_KILL_SEG_PCT, float(self.kill_seg_pct))
        self._validate()

    def _follow_overrides(self, given: set[str]) -> None:
        """Move lines the user left alone when an overridden one crosses them."""
        kill_ratio = REFERENCE_KILL_SWAP_GB / REFERENCE_PAUSE_SWAP_GB
        resume_ratio = REFERENCE_RESUME_SWAP_GB / REFERENCE_PAUSE_SWAP_GB
        if self.pause_swap_gb >= self.kill_swap_gb:
            if "kill_swap_gb" not in given:
                self.kill_swap_gb = round(self.pause_swap_gb * kill_ratio, 2)
            elif "pause_swap_gb" not in given:
                self.pause_swap_gb = round(self.kill_swap_gb / kill_ratio, 2)
        if self.resume_swap_gb >= self.pause_swap_gb and "resume_swap_gb" not in given:
            self.resume_swap_gb = round(self.pause_swap_gb * resume_ratio, 2)
        if self.pause_seg_pct >= self.kill_seg_pct:
            if "kill_seg_pct" not in given:
                self.kill_seg_pct = min(100.0, self.pause_seg_pct + _SEG_STEP)
            elif "pause_seg_pct" not in given:
                self.pause_seg_pct = self.kill_seg_pct - _SEG_STEP
        if self.resume_seg_pct >= self.pause_seg_pct and "resume_seg_pct" not in given:
            self.resume_seg_pct = self.pause_seg_pct - _SEG_STEP

    def _require_finite(self, name: str, minimum: float = 0.0) -> None:
        value = getattr(self, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ConfigError(f"{name} must be a finite number, got {value!r}")
        if value < minimum:
            raise ConfigError(f"{name} must be at least {minimum:g}, got {value!r}")

    def _validate(self) -> None:
        for name in _NUMERIC_FIELDS:
            if name != "available_swap_gb":
                self._require_finite(name)
        if not 0 <= self.resume_swap_gb < self.pause_swap_gb < self.kill_swap_gb:
            raise ConfigError(
                "swap lines must satisfy resume < pause < kill, got "
                f"{self.resume_swap_gb} / {self.pause_swap_gb} / {self.kill_swap_gb}")
        if not (0 <= self.resume_seg_pct < self.pause_seg_pct < self.kill_seg_pct
                <= self.immediate_kill_seg_pct):
            raise ConfigError(
                "compressor lines must satisfy resume < pause < kill <= immediate kill, got "
                f"{self.resume_seg_pct} / {self.pause_seg_pct} / {self.kill_seg_pct} / "
                f"{self.immediate_kill_seg_pct}")
        if self.storm_samples < 1:
            raise ConfigError("storm_samples must be at least 1")

    @property
    def effective_pool_gb(self) -> float:
        """Return the configured admission pool cap."""
        return float(self.pool_cap_gb)

    def thresholds(self) -> dict[str, Any]:
        """Return the lines in force, for status output."""
        names = ("physical_memory_gb", "available_swap_gb", "pool_cap_gb",
                 "resume_swap_gb", "pause_swap_gb", "kill_swap_gb",
                 "resume_seg_pct", "pause_seg_pct", "kill_seg_pct",
                 "wired_warn_gb", "evict_wired_gb", "min_disk_free_gb",
                 "min_worker_rss_gb", "thrash_swapins_per_sec", "storm_samples",
                 "swap_needs_pressure", "storm_pauses", "swap_kill_delay_sec", "max_pause_sec",
                 "pause_climb_seg_delta", "pause_climb_swap_delta")
        return {name: getattr(self, name) for name in names}

    def path(self, name: str) -> Path:
        """Resolve a state filename below the configured state directory."""
        return self.state_dir / name

    def ensure_state_dir(self) -> None:
        """Create the state directory with private permissions."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass

    @classmethod
    def from_environment(cls, **overrides: object) -> "GovernorConfig":
        """Build configuration from ``ASMG_*`` variables only."""
        values = _environment_values(os.environ)
        values.update(overrides)
        return cls(**values)

    @classmethod
    def load(cls, config_path: Optional[object] = None,
             environ: Optional[Mapping[str, str]] = None,
             **overrides: object) -> "GovernorConfig":
        """Build configuration: overrides > environment > file > derived.

        The file is ``config_path``, else ``$ASMG_CONFIG``, else
        ``~/.config/apple-silicon-memory-governor/config.json`` when present.
        """
        env = os.environ if environ is None else environ
        chosen = config_path or env.get("ASMG_CONFIG")
        path = Path(str(chosen)).expanduser() if chosen else default_config_path()
        values = _file_values(path) if chosen or path.exists() else {}
        values.update(_environment_values(env))
        if env.get("ASMG_STATE_DIR"):
            values["state_dir"] = Path(env["ASMG_STATE_DIR"])
        values.update({key: value for key, value in overrides.items() if value is not None})
        if values.get("available_swap_gb") is None:
            from .probes import probe_available_swap_gb
            values["available_swap_gb"] = probe_available_swap_gb()
        return cls(**values)


_BOOL_FIELDS = frozenset({"swap_needs_pressure", "storm_pauses"})
_INT_FIELDS = frozenset({"storm_samples"})
_LIST_FIELDS = frozenset({"protected_basenames", "protected_arg_substrings"})
_NUMERIC_FIELDS = tuple(
    item.name for item in dataclasses.fields(GovernorConfig)
    if item.name not in _BOOL_FIELDS | _LIST_FIELDS | {"state_dir", "lock_marker_paths"})


def default_config_path() -> Path:
    """Return the config file read when none is named explicitly."""
    return Path.home() / ".config/apple-silicon-memory-governor/config.json"


def _coerce(name: str, value: Any, source: str) -> Any:
    """Convert one file or environment value to its field type."""
    if name in _BOOL_FIELDS:
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
        raise ConfigError(f"{source}: expected true or false, got {value!r}")
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
        if name in _INT_FIELDS:
            if number != int(number):
                raise ValueError
            return int(number)
        return number
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(f"{source}: expected a number, got {value!r}") from None


def _environment_values(env: Mapping[str, str]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name in _NUMERIC_FIELDS + tuple(sorted(_BOOL_FIELDS)):
        variable = "ASMG_" + name.upper()
        if env.get(variable, "").strip():
            values[name] = _coerce(name, env[variable], variable)
    return values


def _file_values(path: Path) -> dict[str, Any]:
    """Read a JSON config file; unknown keys are errors, not surprises."""
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror}") from None
    except ValueError as exc:
        raise ConfigError(f"config file {path} is not valid JSON: {exc}") from None
    if not isinstance(loaded, dict):
        raise ConfigError(f"config file {path} must contain a JSON object")
    values: dict[str, Any] = {}
    for name, value in loaded.items():
        source = f"{path}: {name}"
        if name == "state_dir":
            values[name] = Path(str(value))
        elif name in _LIST_FIELDS:
            if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
                raise ConfigError(f"{source}: expected a list of non-empty strings")
            # Additions only: a config file cannot un-protect the built-in names.
            values[name] = value
        elif name in _NUMERIC_FIELDS or name in _BOOL_FIELDS:
            values[name] = _coerce(name, value, source)
        else:
            raise ConfigError(f"{source}: unknown setting")
    fields = {item.name: item for item in dataclasses.fields(GovernorConfig)}
    if "protected_basenames" in values:
        values["protected_basenames"] = (
            fields["protected_basenames"].default_factory() | frozenset(values["protected_basenames"]))
    if "protected_arg_substrings" in values:
        values["protected_arg_substrings"] = (
            fields["protected_arg_substrings"].default + tuple(values["protected_arg_substrings"]))
    return values
