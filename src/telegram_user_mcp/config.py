from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_ROOT = Path.home() / ".telegram-user-mcp"
_WEBK = "https://web.telegram.org/k/"


@dataclass(frozen=True)
class Config:
    mode: str = "prod"
    headed: bool = False
    profile_dir: Path = DEFAULT_ROOT / "profile-prod"
    idle_seconds: float = 90
    artifact_dir: Path | None = None

    @staticmethod
    def from_env(env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        mode = env.get("TG_MCP_MODE", "prod").lower()
        if mode not in ("prod", "test"):
            raise ValueError(f"TG_MCP_MODE must be 'prod' or 'test', got {mode!r}")
        headed = env.get("TG_MCP_HEADED", "") in ("1", "true", "yes")
        profile = env.get("TG_MCP_PROFILE_DIR")
        profile_dir = Path(profile) if profile else DEFAULT_ROOT / f"profile-{mode}"
        try:
            idle_seconds = float(env.get("TG_MCP_IDLE_SECONDS", "90"))
        except ValueError as error:
            raise ValueError("TG_MCP_IDLE_SECONDS must be a finite number >= 0") from error
        if not math.isfinite(idle_seconds) or idle_seconds < 0:
            raise ValueError("TG_MCP_IDLE_SECONDS must be a finite number >= 0")
        artifact_dir = env.get("TG_MCP_ARTIFACT_DIR")
        return Config(mode=mode, headed=headed, profile_dir=profile_dir,
                      idle_seconds=idle_seconds,
                      artifact_dir=Path(artifact_dir) if artifact_dir else None)

    @property
    def recordings_dir(self) -> Path:
        profile = self.profile_dir.resolve()
        return self.artifact_dir or profile.parent / f"{profile.name or 'profile'}-recordings"

    @property
    def base_url(self) -> str:
        return _WEBK + ("?test=1" if self.mode == "test" else "")
