"""Contract tests for packaged and developer portal assets."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from urllib.parse import quote

import pytest

from demo.constants import BRAND_LOGO_VITE_MODULE
from demo.portal import PortalAssets, discover_portal_root, load_portal_assets
from demo.support import KULHAD_FLOATING_LINK


def _write_portal(root: Path, *, organizer_bundle: str = "assets/organizer-a1.js") -> None:
    """Write the minimal portal fixture with a configurable organizer bundle."""
    (root / ".vite").mkdir(parents=True)
    (root / "assets").mkdir()
    page = "<!doctype html><html><head><title>Demo</title></head><body></body></html>"
    (root / "index.html").write_text(page, encoding="utf-8")
    (root / ".vite" / "manifest.json").write_text(
        json.dumps({"src/features/organizer/organizer.jsx": {"file": organizer_bundle}}),
        encoding="utf-8",
    )
    if organizer_bundle == "assets/organizer-a1.js":
        (root / organizer_bundle).write_text("export {};", encoding="utf-8")
    (root / "routes.json").write_text(
        json.dumps(
            {
                "public": ["/", "/register", "/reveal"],
                "organizer": ["", "/setup", "/users"],
            }
        ),
        encoding="utf-8",
    )


def test_organizer_shell_matches_container_injection(tmp_path: Path) -> None:
    """The demo-only support button and organizer tags are injected into the shells."""
    root = tmp_path / "dist"
    _write_portal(root)
    admin_root = "/private/organizer"
    original = (root / "index.html").read_text(encoding="utf-8")
    expected_tags = (
        f'<meta name="organizer-root" content="{quote(admin_root, safe="")}">\n'
        '    <link rel="modulepreload" href="/assets/organizer-a1.js">'
    )

    portal = load_portal_assets(root, admin_root=admin_root)

    assert portal.public_shell == original.replace(
        "</body>", f"    {KULHAD_FLOATING_LINK}\n  </body>", 1
    )
    assert portal.organizer_shell == original.replace(
        "</head>", f"    {expected_tags}\n  </head>", 1
    ).replace("</body>", f"    {KULHAD_FLOATING_LINK}\n  </body>", 1)
    assert portal.public_routes == frozenset({"/", "/register", "/reveal"})
    assert portal.organizer_routes == frozenset(
        {"/private/organizer", "/private/organizer/setup", "/private/organizer/users"}
    )


def test_packaged_portal_wins_over_developer_build(tmp_path: Path) -> None:
    """Release assets are preferred whenever both locations exist."""
    packaged = tmp_path / "demo" / "_portal"
    developer = tmp_path / "frontend" / "dist"
    _write_portal(packaged)
    _write_portal(developer)

    assert discover_portal_root(packaged=packaged, developer=developer) == packaged


def test_missing_portal_has_a_one_line_build_hint(tmp_path: Path) -> None:
    """A clean checkout fails locally with a concrete offline build command."""
    packaged = tmp_path / "demo" / "_portal"
    developer = tmp_path / "frontend" / "dist"

    with pytest.raises(SystemExit, match="npm --prefix frontend") as error:
        discover_portal_root(packaged=packaged, developer=developer)

    assert "\n" not in str(error.value)


@pytest.mark.parametrize(
    "missing_entry",
    ["index.html", "routes.json", ".vite/manifest.json", "assets-directory", "assets-file"],
)
def test_discover_portal_root_rejects_every_incomplete_asset_entry(
    tmp_path: Path,
    missing_entry: str,
) -> None:
    """Every required portal file or directory is a distinct discovery entry."""
    packaged = tmp_path / "demo" / "_portal"
    developer = tmp_path / "frontend" / "dist"
    _write_portal(packaged)

    if missing_entry == "assets-directory":
        shutil.rmtree(packaged / "assets")
    elif missing_entry == "assets-file":
        shutil.rmtree(packaged / "assets")
        (packaged / "assets").write_text("not a directory", encoding="utf-8")
    else:
        (packaged / missing_entry).unlink()

    with pytest.raises(SystemExit, match="Portal build missing"):
        discover_portal_root(packaged=packaged, developer=developer)


@pytest.mark.parametrize(
    "missing_entry",
    ["index.html", "routes.json", ".vite/manifest.json", "assets-directory", "assets-file"],
)
def test_load_portal_assets_rejects_every_incomplete_asset_entry(
    tmp_path: Path,
    missing_entry: str,
) -> None:
    """Portal loading rejects missing files and an assets path that is not a directory."""
    root = tmp_path / "dist"
    _write_portal(root)

    if missing_entry == "assets-directory":
        shutil.rmtree(root / "assets")
    elif missing_entry == "assets-file":
        shutil.rmtree(root / "assets")
        (root / "assets").write_text("not a directory", encoding="utf-8")
    else:
        (root / missing_entry).unlink()

    with pytest.raises(ValueError, match="portal root is incomplete"):
        load_portal_assets(root, admin_root="/private/organizer")


def test_manifest_rejects_non_asset_bundle(tmp_path: Path) -> None:
    """The preload file cannot escape the known asset namespace."""
    root = tmp_path / "dist"
    _write_portal(root, organizer_bundle="../organizer.js")

    with pytest.raises(ValueError, match="plain asset file"):
        load_portal_assets(root, admin_root="/private/organizer")


def test_manifest_resolves_valid_brand_logo(tmp_path: Path) -> None:
    """The optional brand logo resolves from /assets when the built file exists."""
    root = tmp_path / "dist"
    _write_portal(root)
    manifest_path = root / ".vite" / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "src/features/organizer/organizer.jsx": {"file": "assets/organizer-a1.js"},
                BRAND_LOGO_VITE_MODULE: {"file": "assets/secret-santa-a1.svg"},
            }
        ),
        encoding="utf-8",
    )
    (root / "assets" / "secret-santa-a1.svg").write_text("<svg></svg>", encoding="utf-8")

    portal = load_portal_assets(root, admin_root="/private/organizer")

    assert portal.logo_url == "/assets/secret-santa-a1.svg"


def test_manifest_rejects_missing_brand_logo_file(tmp_path: Path) -> None:
    """A manifested SVG must exist in the completed portal build."""
    root = tmp_path / "dist"
    _write_portal(root)
    (root / ".vite" / "manifest.json").write_text(
        json.dumps(
            {
                "src/features/organizer/organizer.jsx": {"file": "assets/organizer-a1.js"},
                BRAND_LOGO_VITE_MODULE: {"file": "assets/secret-santa-a1.svg"},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="brand logo asset is missing"):
        load_portal_assets(root, admin_root="/private/organizer")


def test_manifest_rejects_brand_logo_traversal(tmp_path: Path) -> None:
    """The optional brand logo cannot escape the asset directory."""
    root = tmp_path / "dist"
    _write_portal(root)
    (root / ".vite" / "manifest.json").write_text(
        json.dumps(
            {
                "src/features/organizer/organizer.jsx": {"file": "assets/organizer-a1.js"},
                BRAND_LOGO_VITE_MODULE: {"file": "../secret-santa.svg"},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="brand logo path is not a plain asset file"):
        load_portal_assets(root, admin_root="/private/organizer")


def test_manifest_rejects_symlinked_brand_logo(tmp_path: Path) -> None:
    """A manifested logo must not resolve through a filesystem symlink."""
    root = tmp_path / "dist"
    _write_portal(root)
    (root / ".vite" / "manifest.json").write_text(
        json.dumps(
            {
                "src/features/organizer/organizer.jsx": {"file": "assets/organizer-a1.js"},
                BRAND_LOGO_VITE_MODULE: {"file": "assets/secret-santa-a1.svg"},
            }
        ),
        encoding="utf-8",
    )
    target = root / "assets" / "logo-target.svg"
    target.write_text("<svg></svg>", encoding="utf-8")
    link = root / "assets" / "secret-santa-a1.svg"
    try:
        link.symlink_to(target)
    except OSError as error:
        if os.name == "nt":
            pytest.skip(f"Windows symlink privilege is unavailable: {error}")
        raise

    with pytest.raises(ValueError, match="brand logo asset must not be a symlink"):
        load_portal_assets(root, admin_root="/private/organizer")


def test_portal_assets_type_is_a_reusable_contract(tmp_path: Path) -> None:
    """The server receives all route and shell facts in one typed value."""
    _write_portal(tmp_path)
    assert isinstance(load_portal_assets(tmp_path, admin_root="/private"), PortalAssets)
