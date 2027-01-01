from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
from typing import Any, Mapping


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_VERSION_FILE = PROJECT_ROOT / "VERSION"
DEFAULT_BUILD_INFO_FILE = PROJECT_ROOT / "build_info.json"


@dataclass(frozen=True)
class ServerVersionInfo:
    version: str
    build_number: int
    git_sha: str = "unknown"
    built_at: str = "unknown"

    @property
    def full_version(self) -> str:
        return f"{self.version}+{self.build_number}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "build_number": self.build_number,
            "full_version": self.full_version,
            "git_sha": self.git_sha,
            "built_at": self.built_at,
        }


def _parse_version_string(raw: str) -> tuple[str, int]:
    cleaned = raw.strip()
    if not cleaned:
        return "0.0.0", 0
    if "+" in cleaned:
        version_part, build_part = cleaned.split("+", 1)
        version = version_part.strip() or "0.0.0"
        try:
            build_number = int(build_part.strip())
        except ValueError:
            build_number = 0
        return version, build_number
    return cleaned, 0


def _read_version_file(version_file: Path) -> tuple[str, int]:
    if not version_file.is_file():
        return "0.0.0", 0
    try:
        return _parse_version_string(version_file.read_text(encoding="utf-8"))
    except OSError:
        return "0.0.0", 0


def _read_build_info_file(build_info_file: Path) -> dict[str, Any]:
    if not build_info_file.is_file():
        return {}
    try:
        data = json.loads(build_info_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_int(value: Any, fallback: int) -> int:
    if value is None or value == "":
        return fallback
    try:
        return int(str(value).strip())
    except ValueError:
        return fallback


def load_server_version_info(
    *,
    env: Mapping[str, str] | None = None,
    version_file: Path = DEFAULT_VERSION_FILE,
    build_info_file: Path = DEFAULT_BUILD_INFO_FILE,
) -> ServerVersionInfo:
    """Load server version metadata with precedence: env > build_info.json > VERSION."""
    source_env = os.environ if env is None else env
    file_version, file_build_number = _read_version_file(version_file)
    build_info = _read_build_info_file(build_info_file)

    env_version = (source_env.get("APP_VERSION") or "").strip()
    info_version = str(build_info.get("version") or "").strip()
    version = env_version or info_version or file_version

    build_number = _parse_int(
        source_env.get("BUILD_NUMBER"),
        _parse_int(build_info.get("build_number"), file_build_number),
    )

    env_git_sha = (source_env.get("GIT_SHA") or "").strip()
    info_git_sha = str(build_info.get("git_sha") or "").strip()
    git_sha = env_git_sha or info_git_sha or "unknown"

    env_built_at = (source_env.get("BUILT_AT") or "").strip()
    info_built_at = str(build_info.get("built_at") or "").strip()
    built_at = env_built_at or info_built_at or "unknown"

    return ServerVersionInfo(
        version=version,
        build_number=build_number,
        git_sha=git_sha,
        built_at=built_at,
    )


@lru_cache(maxsize=1)
def get_server_version_info() -> ServerVersionInfo:
    return load_server_version_info()
