"""Runtime configuration, read once from the environment (plus an optional .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env reader: KEY=VALUE lines, optional quotes, no interpolation.

    Variables already present in the real environment win, and blank values are
    skipped so an untouched `.env.example` copy never masks a real key.
    """
    path = path or Path.cwd() / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if value and value[0] in "\"'":
            value = value[1:].partition(value[0])[0]  # quoted: up to the closing quote
        else:
            value = value.split(" #", 1)[0].strip()  # unquoted: drop a trailing comment
        if key and value and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    default_model: str = "offline"

    # Credentials the connector uses against the simulated vendor. They are
    # demo values for an in-process fake, not secrets.
    vendor_client_id: str = "seatops-connector"
    vendor_client_secret: str = "demo-secret"

    # Blast-radius limit: one change set may not touch more people than this.
    max_moves_per_change_set: int = 25

    # Agent budgets. A run that exceeds either one fails closed.
    agent_max_turns: int = 14
    agent_max_tool_calls: int = 28

    @property
    def vendor_db(self) -> Path:
        return self.data_dir / "spacecloud.db"

    @property
    def app_db(self) -> Path:
        return self.data_dir / "seatops.db"


def get_settings(data_dir: Path | str | None = None) -> Settings:
    load_dotenv()
    root = Path(data_dir or os.environ.get("SEATOPS_DATA_DIR") or "data").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return Settings(data_dir=root, default_model=os.environ.get("SEATOPS_MODEL", "offline"))
