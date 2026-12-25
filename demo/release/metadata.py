"""Release metadata derived from the project configuration."""

from __future__ import annotations

import platform
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEMO_RUNTIME_PACKAGE_NAMES: Final[tuple[str, ...]] = (
    "babel",
    "cryptography",
    "fastapi",
    "httpx",
    "itsdangerous",
    "jinja2",
    "openpyxl",
    "pillow",
    "pillow-heif",
    "pydantic",
    "pydantic-settings",
    "pyotp",
    "python-dotenv",
    "python-multipart",
    "tzdata",
    "uvicorn",
)
STANDALONE_PLATFORMS: Final[tuple[tuple[str, str], ...]] = (
    ("Windows", "windows"),
    ("macOS", "darwin"),
    ("Linux", "linux"),
)
_PROJECT_DEPENDENCY_BLOCK = re.compile(r"(?ms)^dependencies = \[\n.*?^\]\n")


class ReleaseBuildError(RuntimeError):
    """A release artifact could not be staged, built or smoke-tested."""


@dataclass(frozen=True, slots=True)
class HealthResponse:
    status: str


@dataclass(frozen=True, slots=True)
class ParticipantPass:
    giver_id: str
    pin: str


@dataclass(frozen=True, slots=True)
class OrganizerCredentials:
    pin: str
    totp: str


@dataclass(frozen=True, slots=True)
class DemoSessionSummary:
    participant_passes: tuple[ParticipantPass, ...]
    organizer: OrganizerCredentials


def _nonempty(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ReleaseBuildError(f"Demo session field {label} must be a non-empty string.")
    return value


def parse_session(payload: dict[str, object]) -> DemoSessionSummary:
    """Validate and type the demo helper session response."""
    raw_passes, raw_organizer = payload.get("participant_passes"), payload.get("organizer")
    if not isinstance(raw_passes, list) or not raw_passes or not isinstance(raw_organizer, dict):
        raise ReleaseBuildError("Demo helper data is unavailable in the release artifact.")
    passes: list[ParticipantPass] = []
    for raw in raw_passes:
        if not isinstance(raw, dict):
            raise ReleaseBuildError("Participant pass data is invalid in the release artifact.")
        passes.append(
            ParticipantPass(
                _nonempty(raw.get("giver_id"), "giver_id"),
                _nonempty(raw.get("pin"), "pin"),
            )
        )
    return DemoSessionSummary(
        tuple(passes),
        OrganizerCredentials(
            _nonempty(raw_organizer.get("pin"), "organizer.pin"),
            _nonempty(raw_organizer.get("totp"), "organizer.totp"),
        ),
    )


@dataclass(frozen=True, slots=True)
class ReleaseMetadata:
    """Validated release values owned by pyproject.toml."""

    project_name: str
    wheel_distribution: str
    version: str
    script_name: str

    @property
    def wheel_filename(self) -> str:
        """Return the universal wheel filename for this release."""
        return f"{self.wheel_distribution}-{self.version}-py3-none-any.whl"

    def standalone_release_name(self, system: str | None = None) -> str:
        """Return the release-wide standalone filename for one supported OS."""
        current = (system or platform.system()).lower()
        platform_names = {
            system_name: display_name for display_name, system_name in STANDALONE_PLATFORMS
        }
        platform_name = platform_names.get(current)
        if platform_name is None:
            raise ReleaseBuildError(f"Unsupported standalone release platform: {current}.")
        release_system = dict(STANDALONE_PLATFORMS)[platform_name].lower()
        asset_system = "macos" if release_system == "darwin" else release_system
        extension = ".exe" if current == "windows" else ""
        return f"{self.script_name}-{asset_system}{extension}"

    def release_assets(self) -> tuple[tuple[str, str], ...]:
        """Return the ordered GitHub release standalone asset names."""
        return tuple(
            (display_name, self.standalone_release_name(system_name))
            for display_name, system_name in STANDALONE_PLATFORMS
        )


def _required_table(data: dict[str, object], name: str) -> dict[str, object]:
    value = data.get(name)
    if not isinstance(value, dict):
        raise ReleaseBuildError(f"pyproject.toml is missing the [{name}] table.")
    return value


def load_release_metadata(pyproject_path: Path | None = None) -> ReleaseMetadata:
    """Load and validate release metadata from the project configuration."""
    path = pyproject_path or Path(__file__).resolve().parents[2] / "pyproject.toml"
    project = _required_table(tomllib.loads(path.read_text(encoding="utf-8")), "project")
    name = project.get("name")
    version = project.get("version")
    if not isinstance(name, str) or not name.strip():
        raise ReleaseBuildError("pyproject.toml project.name must be a non-empty string.")
    if not isinstance(version, str) or not version.strip():
        raise ReleaseBuildError("pyproject.toml project.version must be a non-empty string.")
    scripts = _required_table(project, "scripts")
    if len(scripts) != 1:
        raise ReleaseBuildError("pyproject.toml must define exactly one project script.")
    script_name, target = next(iter(scripts.items()))
    if not script_name.strip() or not isinstance(target, str) or not target.strip():
        raise ReleaseBuildError("pyproject.toml project script must have non-empty values.")
    return ReleaseMetadata(
        project_name=name,
        wheel_distribution=re.sub(r"[-.]+", "_", name),
        version=version,
        script_name=script_name,
    )


def dependency_name(specification: str) -> str:
    """Return a normalized distribution name from one PEP 508 dependency string."""
    return re.split(r"[<=>!~; \[]", specification, maxsplit=1)[0].lower().replace("_", "-")


def slim_project_text(original: str) -> str:
    """Trim staged dependencies and include the hidden Vite manifest in package data."""
    parsed = tomllib.loads(original)
    dependencies = parsed["project"]["dependencies"]
    if not isinstance(dependencies, list) or not all(
        isinstance(item, str) for item in dependencies
    ):
        raise ReleaseBuildError("The project dependency list is not a string array.")
    retained = [
        item for item in dependencies if dependency_name(item) in DEMO_RUNTIME_PACKAGE_NAMES
    ]
    retained_names = {dependency_name(item) for item in retained}
    missing = set(DEMO_RUNTIME_PACKAGE_NAMES) - retained_names
    if missing:
        raise ReleaseBuildError(
            "The project dependency list is missing required demo packages: "
            f"{', '.join(sorted(missing))}."
        )
    rendered = "dependencies = [\n" + "".join(f'    "{item}",\n' for item in retained) + "]\n"
    changed, count = _PROJECT_DEPENDENCY_BLOCK.subn(rendered, original, count=1)
    if count != 1:
        raise ReleaseBuildError("Could not replace the staged project dependency list.")
    portal_data = 'demo = ["web/*", "_portal/**/*"]'
    complete_portal_data = 'demo = ["web/*", "_portal/**/*", "_portal/.vite/*"]'
    if changed.count(complete_portal_data) != 1:
        if changed.count(portal_data) != 1:
            raise ReleaseBuildError(
                "Could not add the hidden Vite manifest to staged package data."
            )
        changed = changed.replace(portal_data, complete_portal_data)
    actual = set(tomllib.loads(changed)["project"]["dependencies"])
    if actual != set(retained):
        raise ReleaseBuildError("The staged dependency rewrite did not preserve the expected list.")
    return changed
