"""Offline validation of local engine paths and addresses."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class EngineConfig:
    data_dir: Path
    legacy_dir: Path = Path("E:/PCA/Data")
    bind_host: str = "127.0.0.1"
    port: int = 0

    def __post_init__(self) -> None:
        if self.bind_host != "127.0.0.1" or not 0 <= self.port <= 65535:
            raise ValueError("Engine must use an IPv4 loopback address and valid port")
        if not self.data_dir.is_absolute():
            raise ValueError("Data directory must be absolute")
        data = self.data_dir.resolve()
        legacy = self.legacy_dir.resolve()
        if data.is_relative_to(legacy) or legacy.is_relative_to(data):
            raise ValueError("Engine data directory overlaps the legacy root")
        object.__setattr__(self, "data_dir", data)
