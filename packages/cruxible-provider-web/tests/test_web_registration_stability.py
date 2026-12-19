"""Drift guards on the package's registration and its manifest transcription."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import cruxible_provider_web
import pytest
from cruxible_provider_runtime.manifest import ENTRYPOINT_GROUP, ProviderManifest
from cruxible_provider_runtime.registration import load_registration
from cruxible_provider_web import operations
from cruxible_provider_web.dom import WebRenderDom
from cruxible_provider_web.fetch import WebFetch
from cruxible_provider_web.pages import WebFetchPages
from cruxible_provider_web.render import WebRender
from cruxible_provider_web.search import SearxngSearch

SRC = Path(cruxible_provider_web.__file__).resolve().parent
BUNDLE = load_registration(cruxible_provider_web.PACKAGE_ROOT)

SERVED = {
    operations.FETCH_OPERATION: WebFetch,
    operations.FETCH_PAGES_OPERATION: WebFetchPages,
    operations.RENDER_OPERATION: WebRender,
    operations.RENDER_DOM_OPERATION: WebRenderDom,
    operations.SEARCH_OPERATION: SearxngSearch,
}

#: The one derive: pure computation over a Capture. The rest read the world.
EFFECTS = {
    operations.FETCH_OPERATION: "external_read",
    operations.FETCH_PAGES_OPERATION: "external_read",
    operations.RENDER_OPERATION: "pure",
    operations.RENDER_DOM_OPERATION: "external_read",
    operations.SEARCH_OPERATION: "external_read",
}

# Every module whose code path an operation's run can reach, per operation.
# ``addresses.py`` is reached by the three operations that build a guard;
# search.web's client carries none, so its run never reaches the guard's refusal.
REACHED_MODULES = {
    operations.FETCH_OPERATION: ("fetch.py", "http.py", "addresses.py", "coordinate.py"),
    operations.FETCH_PAGES_OPERATION: (
        "pages.py",
        "fetch.py",
        "http.py",
        "addresses.py",
        "coordinate.py",
    ),
    operations.RENDER_OPERATION: ("render.py", "engines.py", "coordinate.py"),
    operations.RENDER_DOM_OPERATION: (
        "dom.py",
        "browser.py",
        "addresses.py",
        "coordinate.py",
        "recordings.py",
    ),
    operations.SEARCH_OPERATION: ("search.py", "http.py", "coordinate.py"),
}


def test_the_registration_declares_what_each_entrypoint_serves() -> None:
    assert [item.name for item in BUNDLE.operations] == [
        "search.web",
        "web.fetch",
        "web.fetch.pages",
        "web.render",
        "web.render.dom",
    ]
    for operation in BUNDLE.operations:
        entrypoint = SERVED[operation.name]
        assert entrypoint.operations == (operation.name,)
        assert operation.entrypoint == f"{entrypoint.__module__}:{entrypoint.__qualname__}"
        assert operation.effect == EFFECTS[operation.name]
        assert operation.in_.spelling == f"{operation.name}.request@1"
        # The result Contract is the served capability's own (the base kit's copy).
        (served,) = operation.serves
        assert operation.out.spelling == f"{served}.result@1"
        for code, refusal in operation.refusals.items():
            assert refusal.contract.spelling == f"{operation.name}.refusal.{code}@1"


#: The base kit capability each operation serves (design note §7.4.1).
SERVES = {
    operations.FETCH_OPERATION: ("web.fetch",),
    operations.FETCH_PAGES_OPERATION: ("web.fetch.pages",),
    operations.RENDER_OPERATION: ("web.render",),
    operations.RENDER_DOM_OPERATION: ("web.render.dom",),
    operations.SEARCH_OPERATION: ("web.search",),
}
REPOSITORY = "https://github.com/cruxible-ai/cruxible-providers"


def test_each_operation_serves_its_base_kit_capability_and_names_its_source() -> None:
    """``serves`` names the capability; ``source`` is the entrypoint's module in this repo."""

    repo_root = SRC.parents[3]
    for operation in BUNDLE.operations:
        assert operation.serves == SERVES[operation.name]
        module = operation.entrypoint.split(":")[0]
        assert operation.source.repository == REPOSITORY
        assert operation.source.revision is None, "a revision is stamped by a build, not here"
        assert operation.source.path == (
            "packages/cruxible-provider-web/src/" + module.replace(".", "/") + ".py"
        )
        assert (repo_root / operation.source.path).is_file()
        assert operation.description and not operation.may_truncate


@pytest.mark.parametrize("name", sorted(REACHED_MODULES))
def test_the_declared_refusals_are_the_codes_the_code_can_return(name: str) -> None:
    """Every operation-refusal constant the reached code uses is declared, and no more."""

    constants = {
        attr: getattr(operations, attr)
        for attr in operations.__all__
        if attr.isupper() and not attr.endswith("_OPERATION")
    }
    used: set[str] = set()
    for module in REACHED_MODULES[name]:
        text = (SRC / module).read_text(encoding="utf-8")
        used |= {value for attr, value in constants.items() if re.search(rf"\b{attr}\b", text)}
    assert set(BUNDLE.operation(name).refusals) == used


def test_the_manifest_version_tracks_the_package_version(manifest: ProviderManifest) -> None:
    assert manifest.distribution.version == cruxible_provider_web.__version__


def test_the_entry_points_are_the_registered_operations(manifest_path: Path) -> None:
    """The registration and the packaging metadata must name the same objects."""

    pyproject = manifest_path.parents[2] / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["entry-points"][
        ENTRYPOINT_GROUP
    ]
    assert declared == BUNDLE.entry_points()


def test_the_declared_extras_exist_in_the_distribution(
    manifest: ProviderManifest, manifest_path: Path
) -> None:
    """An implementation cannot require an engine the distribution cannot install.

    The bind path refuses this against the lock; this catches it against the
    project metadata, which is where it would be introduced.
    """

    pyproject = tomllib.loads(
        (manifest_path.parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    )
    available = set(pyproject["project"].get("optional-dependencies", {}))
    for implementation in manifest.implementations:
        assert set(implementation.requires_extras) <= available


def test_only_the_three_credentialed_operations_declare_optional_secret_slots() -> None:
    assert {
        op.name: [(slot.name, slot.required) for slot in op.secrets]
        for op in BUNDLE.operations
        if op.secrets
    } == {
        "web.fetch": [("credential", False)],
        "web.fetch.pages": [("credential", False)],
        "search.web": [("instance_credential", False)],
    }
