"""Configuration for the Apple Silicon memory governor."""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import FrozenSet, Optional


def _physical_memory_gb() -> float:
    """Return physical memory in GiB, using a portable fallback."""
    try:
        result = subprocess.run(
            ["sysctl", "-n", "hw.memsize"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            check=False,
        )
        return max(1.0, int(result.stdout.strip()) / (1024 ** 3))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 16.0


@dataclass
class GovernorConfig:
    """Runtime policy and persistence settings.

    Values are deliberately explicit so callers can use this class on Linux
    for tests while retaining macOS defaults in production.
    """

    physical_memory_gb: float = field(default_factory=_physical_memory_gb)
    pool_cap_gb: Optional[float] = None
    state_dir: Path = field(default_factory=lambda: Path(
        os.environ.get(
            "ASMG_STATE_DIR",
            str(Path.home() / ".local/state/apple-silicon-memory-governor"),
        )
    ))
    pause_seg_pct: float = 82.0
    pause_swap_gb: float = 62.0
    kill_seg_pct: float = 90.0
    kill_swap_gb: float = 70.0
    resume_seg_pct: float = 74.0
    resume_swap_gb: float = 56.0
    max_pause_sec: float = 180.0
    kill_cooldown_sec: float = 20.0
    resume_cooldown_sec: float = 5.0
    pause_cooldown_sec: float = 10.0
    term_grace_sec: float = 3.0
    min_worker_rss_gb: float = 4.0
    pause_climb_seg_delta: float = 1.2
    pause_climb_swap_delta: float = 1.5
    pause_swapfiles: int = 64
    resume_swapfiles: int = 58
    min_disk_free_gb: float = 35.0
    thrash_swapins_per_sec: float = 3500.0
    protected_basenames: FrozenSet[str] = field(default_factory=lambda: frozenset({
        "zsh", "bash", "sh", "tmux", "screen", "ssh", "sshd", "launchd",
        "loginwindow", "windowserver", "caffeinate", "apple-silicon-memory-governor", "claude", "codex",
    }))
    protected_arg_substrings: tuple[str, ...] = (
        "/applications/", "/system/", "/usr/libexec/", "/usr/sbin/",
        "memory-governor", "language_server", "comfyui", "audio_worker",
    )
    lock_marker_paths: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        """Normalize paths and derive the default effective pool."""
        self.state_dir = Path(self.state_dir).expanduser()
        if self.pool_cap_gb is None:
            self.pool_cap_gb = self.physical_memory_gb + 62.0

    @property
    def effective_pool_gb(self) -> float:
        """Return the configured admission pool cap."""
        return float(self.pool_cap_gb or self.physical_memory_gb)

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
        """Build configuration with optional numeric environment overrides."""
        names = {
            "pause_seg_pct": "ASMG_PAUSE_SEG_PCT",
            "pause_swap_gb": "ASMG_PAUSE_SWAP_GB",
            "kill_seg_pct": "ASMG_KILL_SEG_PCT",
            "kill_swap_gb": "ASMG_KILL_SWAP_GB",
        }
        values: dict[str, object] = {}
        for field_name, env_name in names.items():
            if env_name in os.environ:
                values[field_name] = float(os.environ[env_name])
        values.update(overrides)
        return cls(**values)
