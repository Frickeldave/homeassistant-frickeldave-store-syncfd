"""Tests für Veröffentlichen (Feature ``publish``) in der Erweiterung."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import aiohttp
import fake_base
import pytest
from fake_facade import FakeFacade, FakeImage, FakeProduct
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
)

from custom_components.frickeldave_store_syncfd.const import (
    BASE_DOMAIN,
    CATALOG_PATH,
    DOMAIN,
    IMAGES_PATH,
    VERSION,
)
from custom_components.frickeldave_store_syncfd.errors import SyncError
from custom_components.frickeldave_store_syncfd.publish import (
    BLOB_UPLOAD_CONCURRENCY,
    BLOB_UPLOAD_MIN_START_INTERVAL,
    PUBLISH_TIMEOUT,
    RATE_LIMIT_FALLBACK_DELAY,
    RETRY_ATTEMPTS,
    RETRY_STATUSES,
    FileChange,
    GitHubClient,
    PublishService,
    RemoteTree,
    _RateLimitGate,
    blob_sha,
    build_artifacts,
    diff_artifacts,
    publish_removal_guard,
    unchanged_product_counts,
)
from custom_components.frickeldave_store_syncfd.settings import SyncSettings

TOKEN = "ghp-test-geheim"


@pytest.fixture(autouse=True)
def _no_upload_start_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blob-Startintervall in Tests auf 0 setzen – keine echten Wartezeiten.

    Die Drosselung selbst prüfen eigene Tests mit kleinen Intervallen.
    """

    monkeypatch.setattr(
        "custom_components.frickeldave_store_syncfd.publish.BLOB_UPLOAD_MIN_START_INTERVAL",
        0.0,
    )


# --------------------------------------------------------------------------- Hilfen


class FakeGitHub:
    """Zeichnet Aufrufe auf und hält zwei unabhängige Branch-Stände."""

    def __init__(
        self,
        *,
        remote: dict[str, str] | None = None,
        files: dict[str, bytes] | None = None,
        alternate_remote: dict[str, str] | None = None,
        alternate_files: dict[str, bytes] | None = None,
        alternate_branch: str = "main",
    ) -> None:
        self.remote = dict(remote or {})
        self.files = dict(files or {})
        self.alternate_branch = alternate_branch
        self.alternate_remote = dict(self.remote if alternate_remote is None else alternate_remote)
        self.alternate_files = dict(self.files if alternate_files is None else alternate_files)
        self.commits: list[dict[str, Any]] = []
        self.reads: list[str] = []
        self.read_branches: list[tuple[str, str | None]] = []
        self.tree_reads: list[str | None] = []
        self.closed = False

    def _is_alternate(self, branch: str | None) -> bool:
        return branch is not None and branch == self.alternate_branch

    async def async_read_tree(self, branch: str | None = None) -> RemoteTree:
        self.tree_reads.append(branch)
        if self._is_alternate(branch):
            return RemoteTree(
                head_sha=f"{branch}-head",
                tree_sha=f"{branch}-tree",
                blobs=dict(self.alternate_remote),
            )
        return RemoteTree(head_sha="head-sha", tree_sha="base-tree", blobs=dict(self.remote))

    async def async_read_file(self, path: str, branch: str | None = None) -> bytes | None:
        self.reads.append(path)
        self.read_branches.append((path, branch))
        if self._is_alternate(branch):
            return self.alternate_files.get(path)
        return self.files.get(path)

    async def async_commit(
        self,
        artifacts: dict[str, bytes],
        changes: list[Any],
        *,
        head_sha: str,
        tree_sha: str,
        message: str,
        branch: str | None = None,
    ) -> str:
        target_branch = branch or "dev"
        self.commits.append(
            {
                "artifacts": dict(artifacts),
                "changes": list(changes),
                "head_sha": head_sha,
                "tree_sha": tree_sha,
                "message": message,
                "branch": target_branch,
            }
        )
        if self._is_alternate(target_branch):
            remote = self.alternate_remote
            files = self.alternate_files
        else:
            remote = self.remote
            files = self.files
        for change in changes:
            if change.status == "unchanged":
                continue
            if change.status == "removed":
                remote.pop(change.path, None)
                files.pop(change.path, None)
            else:
                remote[change.path] = blob_sha(artifacts[change.path])
                files[change.path] = artifacts[change.path]
        return f"commit-{len(self.commits)}"

    async def async_close(self) -> None:
        self.closed = True


def _settings(**overrides: Any) -> SyncSettings:
    values: dict[str, Any] = {
        "token": TOKEN,
        "publish_targets": "dev:Preview\nmain:Produktion",
        **overrides,
    }
    return SyncSettings.from_mapping(values)


def _product(
    article: str = "LAABCD",
    *,
    category: str = "LA",
    images: tuple[str, ...] = ("LAABCD-02.jpg", "LAABCD-07.jpg"),
    main: str | None = "LAABCD-07.jpg",
    archived: bool = False,
    name: str = "Schild",
) -> FakeProduct:
    return FakeProduct(
        article_number=article,
        name=name,
        category=category,
        archived=archived,
        stock={"lager": 2, "verkaufsschrank": 1},
        images=tuple(
            FakeImage(name=image, is_main=image == main, order=index)
            for index, image in enumerate(images)
        ),
    )


def _facade(product: FakeProduct | None = None, *, roles: set[str] | None = None) -> FakeFacade:
    products = [product or _product()]
    image_data: dict[tuple[str, str], bytes] = {
        (item.article_number, image.name): f"bild-{image.name}".encode()
        for item in products
        for image in item.images
    }
    return FakeFacade(products, roles=roles, image_data=image_data)


def _service(facade: FakeFacade, fake: FakeGitHub, **overrides: Any) -> PublishService:
    return PublishService(
        facade,
        _settings(**overrides),
        client_factory=lambda _settings: fake,
    )


async def _call(
    hass: HomeAssistant, feature: str, payload: dict[str, Any], facade: FakeFacade
) -> fake_base.CallResult:
    return await fake_base.FakeBase(hass).call(feature, payload, facade=facade)


async def _artifacts(facade: FakeFacade) -> dict[str, bytes]:
    """Veröffentlichungssatz, wie ihn der Service aus der Fassade baut."""

    products = await facade.async_products()
    bundle = await facade.async_build_export()
    return build_artifacts(bundle, products)


def _remote_matching(artifacts: dict[str, bytes]) -> dict[str, str]:
    """Remote-Dateibaum, der exakt dem lokalen Veröffentlichungssatz entspricht."""

    return {path: blob_sha(data) for path, data in artifacts.items()}


async def _setup_entry(hass: HomeAssistant, **options: Any) -> MockConfigEntry:
    mock_integration(hass, MockModule(BASE_DOMAIN), built_in=False)
    hass.config.components.add(BASE_DOMAIN)
    values = {"publish_targets": "dev:Preview\nmain:Produktion", **options}
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=values)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


# --------------------------------------------------------------------------- Plan


async def test_dry_run_reports_changes_without_any_write() -> None:
    facade = _facade()
    fake = FakeGitHub()
    service = _service(facade, fake)
    before = facade.state_hash()

    result = await service.async_publish("dev", dry_run=True)

    assert facade.state_hash() == before, "Dry-Run darf den Store nicht verändern"
    assert facade.batches == []
    assert fake.commits == []
    assert result["dry_run"] is True
    assert result["commit"] is None
    assert result["changed"] is False
    assert result["deployment"]["triggered"] is False
    assert result["deployment"]["would_trigger"] is True
    assert result["counts"]["added"] == 3  # Katalog + zwei Bilder
    assert result["products"]["added"] == 1
    assert result["images"]["added"] == 2
    assert "Dry-Run" in result["summary"]
    assert "nichts geschrieben" in result["summary"]
    catalog_file = next(item for item in result["files"] if item["path"] == CATALOG_PATH)
    assert catalog_file["status"] == "added"
    assert catalog_file["kind"] == "catalog"
    image_files = [item for item in result["files"] if item["kind"] == "image"]
    assert [item["articleNumber"] for item in image_files] == ["LAABCD", "LAABCD"]


async def test_dry_run_with_identical_remote_reports_unchanged_products() -> None:
    """Regression #289: byte-identischer Katalog ⇒ alle Produkte unverändert."""

    facade = _facade()
    artifacts = await _artifacts(facade)
    fake = FakeGitHub(remote=_remote_matching(artifacts))
    service = _service(facade, fake)

    result = await service.async_publish("dev", dry_run=True)

    assert fake.commits == []
    assert fake.reads == [], "unveränderter Katalog darf nicht gelesen werden"
    total_files = len(artifacts)
    assert result["counts"] == {
        "added": 0,
        "changed": 0,
        "removed": 0,
        "unchanged": total_files,
        "total": total_files,
    }
    product_total = len(json.loads(artifacts[CATALOG_PATH])["products"])
    assert result["products"] == {
        "added": 0,
        "changed": 0,
        "removed": 0,
        "unchanged": product_total,
        "total": product_total,
    }
    assert {item["status"] for item in result["files"]} == {"unchanged"}
    assert result["deployment"]["would_trigger"] is False


async def test_dry_run_with_changed_catalog_reports_changed_products() -> None:
    facade = _facade()
    artifacts = await _artifacts(facade)
    remote_catalog = json.loads(artifacts[CATALOG_PATH])
    remote_catalog["products"][0]["name"] = "Geänderter Name"
    remote_bytes = json.dumps(remote_catalog, ensure_ascii=False, indent=2).encode("utf-8")
    remote = _remote_matching(artifacts) | {CATALOG_PATH: blob_sha(remote_bytes)}
    fake = FakeGitHub(remote=remote, files={CATALOG_PATH: remote_bytes})
    service = _service(facade, fake)

    result = await service.async_publish("dev", dry_run=True)

    assert fake.reads == [CATALOG_PATH]
    product_total = len(remote_catalog["products"])
    assert result["products"] == {
        "added": 0,
        "changed": product_total,
        "removed": 0,
        "unchanged": 0,
        "total": product_total,
    }
    assert result["counts"]["changed"] == 1
    assert result["counts"]["unchanged"] == len(artifacts) - 1


def test_unchanged_product_counts_matches_catalog_structure() -> None:
    empty = json.dumps({"products": []}).encode("utf-8")
    assert unchanged_product_counts(empty) == {
        "added": 0,
        "changed": 0,
        "removed": 0,
        "unchanged": 0,
        "total": 0,
    }

    catalog = {"products": [{"articleNumber": "LAABCD"}, {"articleNumber": "WO0001"}]}
    expected = len(catalog["products"])
    assert unchanged_product_counts(json.dumps(catalog).encode("utf-8")) == {
        "added": 0,
        "changed": 0,
        "removed": 0,
        "unchanged": expected,
        "total": expected,
    }


async def test_publish_dev_commits_once_and_is_idempotent() -> None:
    facade = _facade()
    fake = FakeGitHub()
    service = _service(facade, fake)

    first = await service.async_publish("dev", message="chore(catalog): test (#289)")
    assert first["changed"] is True
    assert first["commit"] == "commit-1"
    assert first["deployment"]["triggered"] is True
    assert first["deployment"]["mode"] == "push"
    assert first["deployment"]["workflow"] == ""
    commit = fake.commits[0]
    assert commit["head_sha"] == "head-sha"
    assert commit["tree_sha"] == "base-tree"
    assert commit["message"] == "chore(catalog): test (#289)"
    assert CATALOG_PATH in commit["artifacts"]

    second = await service.async_publish("dev")
    assert second["changed"] is False
    assert second["commit"] is None
    assert second["deployment"]["triggered"] is False
    assert second["deployment"]["would_trigger"] is False
    assert len(fake.commits) == 1, "unveränderter Stand darf keinen zweiten Commit erzeugen"
    assert "Keine Änderungen" in second["summary"]


async def test_publish_main_commits_once_and_is_idempotent() -> None:
    facade = _facade()
    fake = FakeGitHub()
    service = _service(facade, fake)

    first = await service.async_publish("main", message="chore(catalog): test (#289)")

    assert first["target"] == "main"
    assert first["branch"] == "main"
    assert first["compare_branch"] == "main"
    assert first["commit_branch"] == "main"
    assert first["changed"] is True
    assert first["commit"] == "commit-1"
    assert first["deployment"]["triggered"] is True
    assert first["deployment"]["mode"] == "push"
    assert first["deployment"]["workflow"] == ""
    assert fake.tree_reads == ["main"]
    commit = fake.commits[0]
    assert commit["branch"] == "main"
    assert commit["head_sha"] == "main-head"
    assert commit["tree_sha"] == "main-tree"
    assert commit["message"] == "chore(catalog): test (#289)"
    assert CATALOG_PATH in commit["artifacts"]
    assert CATALOG_PATH in fake.alternate_remote

    second = await service.async_publish("main")
    assert second["changed"] is False
    assert second["commit"] is None
    assert second["deployment"]["triggered"] is False
    assert second["deployment"]["would_trigger"] is False
    assert len(fake.commits) == 1
    assert "Keine Änderungen" in second["summary"]


async def test_publish_main_dry_run_compares_against_main_only() -> None:
    facade = _facade()
    artifacts = await _artifacts(facade)
    fake = FakeGitHub(
        remote=_remote_matching(artifacts),
        files=artifacts,
        alternate_remote={},
        alternate_files={},
    )
    service = _service(facade, fake)

    result = await service.async_publish("main", dry_run=True)

    assert fake.commits == []
    assert fake.tree_reads == ["main"]
    assert result["compare_branch"] == "main"
    assert result["commit_branch"] == "main"
    assert result["counts"]["added"] == len(artifacts)
    assert result["products"]["added"] == 1
    assert result["products"]["unchanged"] == 0
    assert fake.read_branches == [(CATALOG_PATH, "main")]
    assert result["deployment"]["triggered"] is False
    assert result["deployment"]["would_trigger"] is True


@pytest.mark.parametrize("dry_run", [False, True])
async def test_publish_main_without_changes_skips_commit_and_deployment(dry_run: bool) -> None:
    facade = _facade()
    artifacts = await _artifacts(facade)
    matching = _remote_matching(artifacts)
    fake = FakeGitHub(
        remote=matching,
        files=artifacts,
        alternate_remote=matching,
        alternate_files=artifacts,
    )
    service = _service(facade, fake)

    result = await service.async_publish("main", dry_run=dry_run)

    assert result["counts"] == {
        "added": 0,
        "changed": 0,
        "removed": 0,
        "unchanged": len(artifacts),
        "total": len(artifacts),
    }
    assert result["products"]["unchanged"] == 1
    assert result["deployment"]["would_trigger"] is False
    assert result["deployment"]["triggered"] is False
    assert fake.commits == []
    expected = (
        "Keine Änderungen: kein Commit und kein Deployment."
        if dry_run
        else "Keine Änderungen: nichts committet, kein Deployment ausgelöst."
    )
    assert expected in result["summary"]


async def test_publish_main_ignores_a_different_dev_branch() -> None:
    facade = _facade()
    artifacts = await _artifacts(facade)
    fake = FakeGitHub(
        remote=_remote_matching(artifacts),
        files=artifacts,
        alternate_remote={},
        alternate_files={},
    )
    service = _service(facade, fake)

    result = await service.async_publish("main")

    assert len(fake.commits) == 1
    commit = fake.commits[0]
    assert commit["branch"] == "main"
    assert commit["head_sha"] == "main-head"
    assert commit["tree_sha"] == "main-tree"
    assert fake.tree_reads == ["main"]
    assert result["commit"] == "commit-1"
    assert result["changed"] is True
    assert result["counts"]["added"] == 3
    assert result["products"]["added"] == 1
    assert "Commit auf main gepusht" in result["summary"]


async def test_publish_supports_any_configured_branch() -> None:
    facade = _facade()
    fake = FakeGitHub(alternate_remote={}, alternate_files={}, alternate_branch="staging")
    service = _service(facade, fake, publish_targets="staging:Staging")

    result = await service.async_publish("staging")

    assert result["target"] == "staging"
    assert result["branch"] == "staging"
    assert fake.tree_reads == ["staging"]
    assert fake.commits[0]["branch"] == "staging"
    assert fake.commits[0]["head_sha"] == "staging-head"
    assert fake.commits[0]["tree_sha"] == "staging-tree"


async def test_publish_dev_still_compares_against_dev_only() -> None:
    facade = _facade()
    artifacts = await _artifacts(facade)
    # Main weicht ab: ein dev-Lauf darf main trotzdem nicht lesen.
    fake = FakeGitHub(remote=_remote_matching(artifacts), alternate_remote={})
    service = _service(facade, fake)

    result = await service.async_publish("dev", dry_run=True)

    assert fake.tree_reads == ["dev"]
    assert result["compare_branch"] == "dev"
    assert result["commit_branch"] == "dev"
    assert result["counts"]["added"] == 0
    assert result["products"]["unchanged"] == 1
    assert "Vergleichsbasis: dev" in result["summary"]


async def test_publish_reports_removed_images() -> None:
    facade = _facade()
    stale = "src/assets/handmade/LA/LAOLT1/LAOLT1-01.jpg"
    fake = FakeGitHub(remote={stale: "deadbeef"})
    service = _service(facade, fake)

    result = await service.async_publish("dev", dry_run=True)

    removed = [item for item in result["files"] if item["status"] == "removed"]
    assert [item["path"] for item in removed] == [stale]
    assert result["counts"]["removed"] == 1


# --------------------------------------------------------------------------- Schutz


async def test_empty_catalog_blocks_publish_with_german_message() -> None:
    facade = FakeFacade([])
    fake = FakeGitHub(remote={CATALOG_PATH: "alter-stand"})
    service = _service(facade, fake)

    with pytest.raises(SyncError) as err:
        await service.async_publish("dev")

    assert err.value.code == "publish_empty_catalog"
    assert err.value.status == 409
    assert "keine Produkte" in err.value.message
    assert "löschen" in err.value.message
    assert fake.commits == []


async def test_catalog_with_only_archived_products_is_blocked() -> None:
    facade = _facade(_product(archived=True))
    fake = FakeGitHub(remote={CATALOG_PATH: "alter-stand"})
    service = _service(facade, fake)

    with pytest.raises(SyncError) as err:
        await service.async_publish("dev")

    assert err.value.code == "publish_empty_catalog"
    assert fake.commits == []


async def test_empty_catalog_dry_run_previews_with_warning() -> None:
    facade = FakeFacade([])
    fake = FakeGitHub(remote={CATALOG_PATH: "alter-stand"})
    service = _service(facade, fake)

    result = await service.async_publish("dev", dry_run=True)

    assert result["dry_run"] is True
    assert result["commit"] is None
    assert result["products"]["total"] == 0
    assert result["warning"], "Dry-Run muss den leeren Katalog ankündigen"
    assert "keine Produkte" in result["warning"]
    assert "Hinweis:" in result["summary"]
    assert fake.commits == []


async def test_empty_catalog_allow_empty_publishes_the_lock_away() -> None:
    facade = FakeFacade([])
    stale = "src/assets/handmade/LA/LAOLT1/LAOLT1-01.jpg"
    fake = FakeGitHub(remote={CATALOG_PATH: "alter-stand", stale: "altes-bild"})
    service = _service(facade, fake)

    result = await service.async_publish("dev", allow_empty=True)

    assert result["changed"] is True
    assert len(fake.commits) == 1
    removed = {change.path for change in fake.commits[0]["changes"] if change.status == "removed"}
    assert stale in removed
    assert result["warning"] and "allow_empty" in result["warning"]


async def test_non_empty_catalog_has_no_warning() -> None:
    facade = _facade()
    service = _service(facade, FakeGitHub())

    result = await service.async_publish("dev", dry_run=True)

    assert result["warning"] is None


async def test_removal_guard_blocks_bulk_deletion_and_needs_confirmation() -> None:
    facade = _facade()
    remote = {CATALOG_PATH: "alter-katalog"}
    for index in range(1, 21):
        article = f"LAOL{index:02d}"
        remote[f"{IMAGES_PATH}/LA/{article}/{article}-01.jpg"] = f"alt-{index}"
    fake = FakeGitHub(remote=remote)
    service = _service(facade, fake)

    preview = await service.async_publish("dev", dry_run=True)
    assert preview["removal_guard"]["triggered"] is True
    assert "löschen" in preview["warning"]
    assert preview["counts"]["removed"] == 20

    with pytest.raises(SyncError) as blocked:
        await service.async_publish("dev")
    assert blocked.value.code == "publish_removals_blocked"
    assert blocked.value.status == 409
    assert "20 von 20" in blocked.value.message
    assert fake.commits == []

    confirmed = await service.async_publish("dev", confirm_removals=True)
    assert confirmed["removal_guard"] == {
        "triggered": True,
        "removed": 20,
        "existing": 20,
        "maxFiles": 10,
        "share": 3,
        "confirmed": True,
    }
    assert confirmed["changed"] is True
    assert len(fake.commits) == 1


async def test_removal_guard_ignores_small_targeted_deletions() -> None:
    facade = _facade()
    remote = {
        CATALOG_PATH: "alter-katalog",
        f"{IMAGES_PATH}/LA/LAOL01/LAOL01-01.jpg": "alt-1",
        f"{IMAGES_PATH}/LA/LAOL02/LAOL02-01.jpg": "alt-2",
    }
    service = _service(facade, FakeGitHub(remote=remote))

    result = await service.async_publish("dev")

    assert result["removal_guard"]["triggered"] is False
    assert result["changed"] is True
    assert result["counts"]["removed"] == 2
    assert result["warning"] is None


def test_publish_removal_guard_thresholds() -> None:
    assert publish_removal_guard(0, 100) is False
    assert publish_removal_guard(2, 5) is False
    assert publish_removal_guard(10, 500) is False
    assert publish_removal_guard(11, 500) is True
    assert publish_removal_guard(5, 12) is True
    assert publish_removal_guard(3, 100) is False
    assert publish_removal_guard(3, 3) is True


# --------------------------------------------------------------------------- Bilder


async def test_image_names_stay_stable_across_publications() -> None:
    facade = _facade()
    fake = FakeGitHub()
    service = _service(facade, fake)
    prefix = f"{IMAGES_PATH}/LA/LAABCD/"

    first = await service.async_publish("dev")
    assert first["changed"] is True
    images = {path.removeprefix(prefix) for path in fake.remote if path.startswith(prefix)}
    assert images == {"LAABCD-01.jpg", "LAABCD-02.jpg"}
    # Das Hauptbild bekommt -01, das zweite Bild behält seine eigene Nummer.
    assert first["images"]["total"] == 2

    second = await service.async_publish("dev")
    assert second["changed"] is False
    assert len(fake.commits) == 1, "stabile Namen dürfen keine Umbenennung erzeugen"


async def test_missing_image_file_is_a_structured_error() -> None:
    product = _product()
    facade = FakeFacade([product], image_data={}, roles={"app_admin", "product"})
    service = _service(facade, FakeGitHub())

    with pytest.raises(SyncError) as err:
        await service.async_publish("dev", dry_run=True)

    assert err.value.code == "publish_artifacts_unavailable"
    assert err.value.status == 409
    assert product.article_number in err.value.message


async def test_build_artifacts_keeps_images_with_their_own_product() -> None:
    shared = b"dasselbe-foto"
    facade = FakeFacade(
        [
            _product("3DHP42", category="3D", images=("3DHP42-01.jpg",), main="3DHP42-01.jpg"),
            _product("LA6BPS", category="LA", images=("LA6BPS-01.jpg",), main="LA6BPS-01.jpg"),
        ],
        image_data={
            ("3DHP42", "3DHP42-01.jpg"): shared,
            ("LA6BPS", "LA6BPS-01.jpg"): shared,
        },
    )
    bundle = await facade.async_build_export()
    products = await facade.async_products()

    artifacts = build_artifacts(bundle, products)

    assert artifacts[f"{IMAGES_PATH}/3D/3DHP42/3DHP42-01.jpg"] == shared
    assert artifacts[f"{IMAGES_PATH}/LA/LA6BPS/LA6BPS-01.jpg"] == shared


async def test_incident_leaves_3d_model_sources_untouched() -> None:
    """Regression d13cb2f: der Publish löschte ``3dmodels/**`` (#289)."""

    facade = FakeFacade(
        [
            _product("3DHP42", category="3D", images=("3DHP42-01.jpg",), main="3DHP42-01.jpg"),
            _product("LA6BPS", category="LA", images=("LA6BPS-01.jpg",), main="LA6BPS-01.jpg"),
        ],
        image_data={
            ("3DHP42", "3DHP42-01.jpg"): b"gemeinsames-foto",
            ("LA6BPS", "LA6BPS-01.jpg"): b"gemeinsames-foto",
        },
    )
    bundle = await facade.async_build_export()
    products = await facade.async_products()
    artifacts = build_artifacts(bundle, products)

    remote = {
        CATALOG_PATH: "alter-katalog",
        f"{IMAGES_PATH}/3dmodels/includes/roundedcube.scad": "scad-blob",
        f"{IMAGES_PATH}/3dmodels/models/Verteilerdose.scad": "scad-blob-2",
    }
    for path, content in artifacts.items():
        if path != CATALOG_PATH:
            remote[path] = blob_sha(content)

    changes = diff_artifacts(artifacts, remote)

    assert [change.path for change in changes if change.status == "removed"] == []
    assert all("3dmodels" not in change.path for change in changes)
    assert [change.path for change in changes if change.status == "changed"] == [CATALOG_PATH]


@pytest.mark.parametrize(
    ("path", "managed"),
    [
        (CATALOG_PATH, True),
        (f"{IMAGES_PATH}/LA/LAKBCD/LAKBCD-01.jpg", True),
        (f"{IMAGES_PATH}/3D/3DHP42/3DHP42-01.jpg", True),
        (f"{IMAGES_PATH}/LA/LA7SQL/LA7SQL-01.jpeg", True),
        (f"{IMAGES_PATH}/LA/LAX/LAX-01.jpg", True),
        (f"{IMAGES_PATH}/3dmodels/models/Verteilerdose.scad", False),
        (f"{IMAGES_PATH}/.gitkeep", False),
        (f"{IMAGES_PATH}/README.md", False),
        (f"{IMAGES_PATH}/LA/LAKBCD/sub/LAKBCD-01.jpg", False),
        (f"{IMAGES_PATH}/LA/OTHER/OTHER-01.jpg", False),
        (f"{IMAGES_PATH}/XX/XXABCD/XXABCD-01.jpg", False),
        (f"{IMAGES_PATH}/LA/LAKBCD/LAKBCD-1.jpg", False),
        (f"{IMAGES_PATH}/LA/LAKBCD/LAKBCD-01.txt", False),
        ("public/data/other.json", False),
    ],
)
def test_is_managed_path_only_covers_catalog_and_product_images(path: str, managed: bool) -> None:
    from custom_components.frickeldave_store_syncfd.publish import _is_managed_path

    assert _is_managed_path(path) is managed


# --------------------------------------------------------------------------- GitHub


class FakeHTTPResponse:
    """aiohttp-Antwort mit echtem Body; ``content_length=None`` = chunked."""

    def __init__(
        self,
        status: int,
        payload: Any = None,
        *,
        content_length: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._payload = payload
        self.content_length = content_length
        self.headers = dict(headers or {})

    async def read(self) -> bytes:
        if isinstance(self._payload, (bytes, bytearray)):
            return bytes(self._payload)
        if self._payload is None:
            return b""
        return json.dumps(self._payload).encode("utf-8")

    async def __aenter__(self) -> FakeHTTPResponse:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class FakeHTTPSession:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def _next(self, method: str, url: str, **kwargs: Any) -> FakeHTTPResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    def request(self, method: str, url: str, **kwargs: Any) -> FakeHTTPResponse:
        return self._next(method, url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> FakeHTTPResponse:
        return self._next("GET", url, **kwargs)

    async def close(self) -> None:
        return None


def _client(
    responses: list[Any], *, retry_delays: tuple[float, ...] = (0.0, 0.0)
) -> tuple[GitHubClient, FakeHTTPSession]:
    session = FakeHTTPSession(responses)
    # Nullverzögerungen: Tests dürfen für den Retry nicht schlafen.
    client = GitHubClient(
        _settings(),
        session=session,
        retry_delays=retry_delays,  # type: ignore[arg-type]
    )
    return client, session


async def test_github_client_commit_uses_base_tree_and_keeps_other_files() -> None:
    client, session = _client(
        [
            FakeHTTPResponse(201, {"sha": "blob-new"}),
            FakeHTTPResponse(201, {"sha": "blob-new-2"}),
            FakeHTTPResponse(201, {"sha": "tree-new"}),
            FakeHTTPResponse(201, {"sha": "commit-new"}),
            FakeHTTPResponse(200, {"ref": "refs/heads/dev"}),
        ]
    )
    changes = [
        FileChange(CATALOG_PATH, "changed", "catalog"),
        FileChange(f"{IMAGES_PATH}/LA/LA0001/LA0001-01.jpg", "added", "image", "LA0001"),
        FileChange(f"{IMAGES_PATH}/LA/LA0002/LA0002-01.jpg", "removed", "image", "LA0002"),
        FileChange(f"{IMAGES_PATH}/LA/LA0003/LA0003-01.jpg", "unchanged", "image", "LA0003"),
    ]
    artifacts = {
        CATALOG_PATH: b"{}",
        f"{IMAGES_PATH}/LA/LA0001/LA0001-01.jpg": b"bild",
    }

    commit = await client.async_commit(
        artifacts, changes, head_sha="head", tree_sha="base-tree", message="test"
    )

    assert commit == "commit-new"
    blobs = [call for call in session.calls if call["url"].endswith("/git/blobs")]
    assert len(blobs) == 2, "nur geänderte und neue Dateien werden hochgeladen"
    assert blobs[0]["json"]["encoding"] == "base64"
    assert base64.b64decode(blobs[0]["json"]["content"]) == b"{}"

    tree_call = next(call for call in session.calls if call["url"].endswith("/git/trees"))
    assert tree_call["json"]["base_tree"] == "base-tree"
    entries = {entry["path"]: entry for entry in tree_call["json"]["tree"]}
    assert entries[f"{IMAGES_PATH}/LA/LA0002/LA0002-01.jpg"]["sha"] is None
    assert f"{IMAGES_PATH}/LA/LA0003/LA0003-01.jpg" not in entries

    commit_call = next(call for call in session.calls if call["url"].endswith("/git/commits"))
    assert commit_call["json"] == {"message": "test", "tree": "tree-new", "parents": ["head"]}
    ref_call = session.calls[-1]
    assert ref_call["method"] == "PATCH"
    assert ref_call["url"].endswith("/git/refs/heads/dev")
    assert ref_call["json"] == {"sha": "commit-new", "force": False}
    assert session.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"


async def test_github_chunked_json_without_content_length_is_read() -> None:
    """Regression #289: ``content_length`` ist bei chunked Antworten ``None``."""

    response = FakeHTTPResponse(200, {"object": {"sha": "head-1"}})
    assert response.content_length is None, "Fixture muss chunked abbilden"
    client, _ = _client([response])

    body = await client._async_json("GET", "https://api.github.com/repos/o/r/git/ref/heads/dev")

    assert body == {"object": {"sha": "head-1"}}


async def test_github_client_reads_the_requested_branch() -> None:
    """Regression #289: der Branch-Parameter landet in der GitHub-URL."""

    client, session = _client(
        [
            FakeHTTPResponse(200, b"katalog"),
            FakeHTTPResponse(200, {"object": {"sha": "main-head"}}),
            FakeHTTPResponse(200, {"tree": {"sha": "main-tree"}}),
            FakeHTTPResponse(
                200,
                {
                    "tree": [{"path": CATALOG_PATH, "type": "blob", "sha": "x"}],
                    "truncated": False,
                },
            ),
        ]
    )
    base = "https://api.github.com/repos/Frickeldave/frickeldave.github.io"

    assert await client.async_read_file(CATALOG_PATH, "main") == b"katalog"
    tree = await client.async_read_tree("main")

    assert tree.head_sha == "main-head"
    assert [call["url"] for call in session.calls] == [
        f"{base}/contents/{CATALOG_PATH}?ref=main",
        f"{base}/git/ref/heads/main",
        f"{base}/git/commits/main-head",
        f"{base}/git/trees/main-tree?recursive=1",
    ]


async def test_dry_run_reads_chunked_github_responses_end_to_end() -> None:
    facade = _facade()
    remote_catalog = json.dumps({"products": []}).encode("utf-8")
    session = FakeHTTPSession(
        [
            FakeHTTPResponse(200, {"object": {"sha": "head-1"}}),
            FakeHTTPResponse(200, {"tree": {"sha": "tree-1"}}),
            FakeHTTPResponse(
                200,
                {
                    "tree": [{"path": CATALOG_PATH, "type": "blob", "sha": "anderer-stand"}],
                    "truncated": False,
                },
            ),
            FakeHTTPResponse(200, remote_catalog),
        ]
    )
    service = PublishService(
        facade,
        _settings(),
        client_factory=lambda settings: GitHubClient(settings, session=session),  # type: ignore[arg-type]
    )

    result = await service.async_publish("dev", dry_run=True)

    assert result["dry_run"] is True
    assert result["commit"] is None
    assert result["counts"]["total"] == 3
    assert result["products"]["added"] == 1


@pytest.mark.parametrize(
    ("status", "body", "code", "fragment"),
    [
        (401, {"message": "Bad credentials"}, "github_unauthorized", "abgelehnt"),
        (404, {"message": "Not Found"}, "github_not_found", "nicht gefunden"),
        (409, {"message": "Conflict"}, "github_conflict", "erneut starten"),
        (502, b"<html>502</html>", "github_unavailable", "nicht erreichbar"),
    ],
)
async def test_github_errors_map_to_german_codes(
    status: int, body: Any, code: str, fragment: str
) -> None:
    attempts = RETRY_ATTEMPTS if status in RETRY_STATUSES else 1
    client, _ = _client([FakeHTTPResponse(status, body) for _ in range(attempts)])

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert err.value.code == code
    assert fragment in err.value.message


async def test_ref_404_names_repository_and_branch_from_path() -> None:
    client, _ = _client([FakeHTTPResponse(404, {"message": "Not Found"})])

    with pytest.raises(SyncError) as err:
        await client.async_read_tree("release/2026")

    assert err.value.code == "github_not_found"
    message = err.value.message
    assert "Frickeldave/frickeldave.github.io" in message
    assert "release/2026" in message
    assert "Contents: Read and write" in message
    assert TOKEN not in message


async def test_blob_404_keeps_the_generic_repository_message() -> None:
    client, _ = _client([FakeHTTPResponse(404, {"message": "Not Found"})])

    with pytest.raises(SyncError) as err:
        await client.async_commit(
            {CATALOG_PATH: b"{}"},
            [FileChange(CATALOG_PATH, "changed", "catalog")],
            head_sha="head",
            tree_sha="base-tree",
            message="test",
        )

    assert err.value.code == "github_not_found"
    assert err.value.message == (
        "Repository „Frickeldave/frickeldave.github.io“ oder Branch nicht gefunden. "
        "Bitte Repository und Token prüfen."
    )


async def test_github_html_success_is_structured_not_a_crash() -> None:
    client, _ = _client([FakeHTTPResponse(200, b"<html>Captive Portal</html>")])

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert err.value.code == "github_unavailable"
    assert "Störungsseite" in err.value.message


async def test_github_empty_response_is_structured_not_attributeerror() -> None:
    client, _ = _client([FakeHTTPResponse(200, None)])

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert err.value.code == "github_failed"
    assert "erwarteten Format" in err.value.message


async def test_commit_rejects_change_without_artifact() -> None:
    client, _ = _client([])

    with pytest.raises(SyncError) as err:
        await client.async_commit(
            {},
            [FileChange(CATALOG_PATH, "changed", "catalog")],
            head_sha="head",
            tree_sha="base",
            message="test",
        )

    assert err.value.code == "publish_artifacts_unavailable"


def _read_tree_responses() -> list[FakeHTTPResponse]:
    return [
        FakeHTTPResponse(200, {"object": {"sha": "head-1"}}),
        FakeHTTPResponse(200, {"tree": {"sha": "tree-1"}}),
        FakeHTTPResponse(200, {"tree": [], "truncated": False}),
    ]


async def test_transient_5xx_is_retried_until_success() -> None:
    """Regression #289: zwei 503 hintereinander dürfen die Veröffentlichung nicht kippen."""

    client, session = _client(
        [
            FakeHTTPResponse(503, {"message": "Service Unavailable"}),
            FakeHTTPResponse(503, {"message": "Service Unavailable"}),
            *_read_tree_responses(),
        ]
    )

    tree = await client.async_read_tree()

    assert tree.head_sha == "head-1"
    assert [call["url"].rsplit("/", 1)[-1] for call in session.calls[:3]] == ["dev"] * 3
    assert len(session.calls) == 5


async def test_persistent_5xx_reports_status_and_github_message() -> None:
    client, session = _client(
        [FakeHTTPResponse(503, {"message": "Service Unavailable"}) for _ in range(RETRY_ATTEMPTS)]
    )

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert err.value.code == "github_unavailable"
    assert "HTTP 503: Service Unavailable" in err.value.message
    assert "Bitte später erneut versuchen." in err.value.message
    assert len(session.calls) == RETRY_ATTEMPTS, "genau drei Versuche insgesamt"


async def test_transport_error_is_retried() -> None:
    client, session = _client([aiohttp.ClientError("Verbindung verloren"), *_read_tree_responses()])

    tree = await client.async_read_tree()

    assert tree.head_sha == "head-1"
    assert len(session.calls) == 4


async def test_ref_update_is_not_retried_on_5xx() -> None:
    """Der Ref-Update ist nicht idempotent: genau ein PATCH, kein Retry."""

    client, session = _client(
        [
            FakeHTTPResponse(201, {"sha": "blob-new"}),
            FakeHTTPResponse(201, {"sha": "tree-new"}),
            FakeHTTPResponse(201, {"sha": "commit-new"}),
            FakeHTTPResponse(500, {"message": "Internal Server Error"}),
        ]
    )

    with pytest.raises(SyncError) as err:
        await client.async_commit(
            {CATALOG_PATH: b"{}"},
            [FileChange(CATALOG_PATH, "changed", "catalog")],
            head_sha="head",
            tree_sha="base",
            message="test",
        )

    assert err.value.code == "github_unavailable"
    assert "HTTP 500: Internal Server Error" in err.value.message
    patches = [call for call in session.calls if call["method"] == "PATCH"]
    assert len(patches) == 1
    assert len(session.calls) == 4


async def test_5xx_message_is_sanitized_to_one_line_without_token() -> None:
    noisy = "Server   Error\n\n  bitte warten  " + "ü" * 400
    client, _ = _client([FakeHTTPResponse(503, {"message": noisy}) for _ in range(RETRY_ATTEMPTS)])

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    message = err.value.message
    assert message.startswith("GitHub ist momentan nicht erreichbar (HTTP 503: Server Error")
    assert "\n" not in message
    # Detail hoechstens MAX_ERROR_DETAIL_LENGTH (200) Zeichen, alles in einer Zeile.
    detail = message.split("HTTP 503: ", 1)[1].split("). Bitte", 1)[0]
    assert len(detail) == 200
    assert TOKEN not in message


async def test_5xx_without_message_reports_status_only() -> None:
    client, _ = _client(
        [FakeHTTPResponse(504, b"<html>Gateway Timeout</html>") for _ in range(RETRY_ATTEMPTS)]
    )

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert "(HTTP 504)" in err.value.message


# --------------------------------------------------------------------------- Rate-Limits


_SECONDARY_LIMIT_BODY = {
    "message": "You have exceeded a secondary rate limit. "
    "Please wait a few minutes before you try again."
}


async def test_secondary_rate_limit_403_is_rate_limited_not_unauthorized() -> None:
    client, _ = _client(
        [
            FakeHTTPResponse(403, _SECONDARY_LIMIT_BODY, headers={"Retry-After": "0"})
            for _ in range(RETRY_ATTEMPTS)
        ]
    )

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert err.value.code == "github_rate_limited"
    assert err.value.status == 429
    message = err.value.message
    assert "Rate-Limit" in message
    assert "kein Problem mit dem Token" in message, "Meldung darf nicht nach Rechten klingen"
    assert "HA-Log" in message and "GitHub-Branch" in message
    assert TOKEN not in message


async def test_primary_rate_limit_is_detected_via_remaining_header() -> None:
    client, _ = _client(
        [
            FakeHTTPResponse(
                403,
                {"message": "Forbidden"},
                headers={"X-RateLimit-Remaining": "0", "Retry-After": "0"},
            )
            for _ in range(RETRY_ATTEMPTS)
        ]
    )

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert err.value.code == "github_rate_limited"
    assert err.value.status == 429


async def test_http_429_is_rate_limited() -> None:
    client, _ = _client(
        [
            FakeHTTPResponse(429, {"message": "Too many requests"}, headers={"Retry-After": "0"})
            for _ in range(RETRY_ATTEMPTS)
        ]
    )

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert err.value.code == "github_rate_limited"
    assert err.value.status == 429


async def test_real_403_without_rate_limit_hint_stays_unauthorized() -> None:
    client, session = _client(
        [FakeHTTPResponse(403, {"message": "Resource not accessible by personal access token"})]
    )

    with pytest.raises(SyncError) as err:
        await client.async_read_tree()

    assert err.value.code == "github_unauthorized"
    assert err.value.status == 502
    assert len(session.calls) == 1, "echte 403 werden nicht wiederholt"


async def test_bytes_path_detects_secondary_rate_limit() -> None:
    """JSON- und Byte-Pfad behandeln Rate-Limits einheitlich."""

    client, _ = _client(
        [
            FakeHTTPResponse(403, _SECONDARY_LIMIT_BODY, headers={"Retry-After": "0"})
            for _ in range(RETRY_ATTEMPTS)
        ]
    )

    with pytest.raises(SyncError) as err:
        await client.async_read_file(CATALOG_PATH)

    assert err.value.code == "github_rate_limited"
    assert err.value.status == 429


class _FakeClock:
    """Steuerbare Uhr für Gate-Tests: Sleep lässt die Zeit kontrolliert vergehen.

    Erst wird yielded (andere Tasks laufen bei stehender Uhr), dann vergeht
    die Zeit – so bleibt prüfbar, was während einer Sperre passiert.
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        await asyncio.sleep(0)
        self.now += delay


def _with_fake_gate(client: GitHubClient, clock: _FakeClock) -> _RateLimitGate:
    """Ersetzt die Gate des Clients durch eine Fake-Clock-Gate."""

    gate = _RateLimitGate(monotonic=clock.monotonic, sleep=clock.sleep)
    client._rate_limit_gate = gate
    return gate


async def test_retry_after_is_passed_unclamped_to_the_gate() -> None:
    """Retry-After 180 muss vollständig am Gate ankommen – keine Kappung."""

    clock = _FakeClock()
    client, _ = _client(
        [
            FakeHTTPResponse(403, _SECONDARY_LIMIT_BODY, headers={"Retry-After": "180"}),
            *_read_tree_responses(),
        ]
    )
    _with_fake_gate(client, clock)

    tree = await client.async_read_tree()

    assert tree.head_sha == "head-1"
    assert clock.sleeps == [180.0], "Server-Wartezeit darf nicht gekappt werden"


async def test_rate_limit_fallback_delay_without_server_hint() -> None:
    clock = _FakeClock()
    client, _ = _client(
        [
            FakeHTTPResponse(403, _SECONDARY_LIMIT_BODY),
            *_read_tree_responses(),
        ]
    )
    _with_fake_gate(client, clock)

    tree = await client.async_read_tree()

    assert tree.head_sha == "head-1"
    assert clock.sleeps == [RATE_LIMIT_FALLBACK_DELAY]


async def test_rate_limit_reset_header_bounds_the_wait() -> None:
    clock = _FakeClock()
    client, _ = _client(
        [
            FakeHTTPResponse(
                403,
                _SECONDARY_LIMIT_BODY,
                headers={
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(time.time()) + 30),
                },
            ),
            *_read_tree_responses(),
        ]
    )
    _with_fake_gate(client, clock)

    tree = await client.async_read_tree()

    assert tree.head_sha == "head-1"
    assert len(clock.sleeps) == 1
    assert 0 < clock.sleeps[0] <= 60, f"Reset-Wartezeit unplausibel: {clock.sleeps}"


async def test_gate_rechecks_an_extended_block() -> None:
    """Verlängert sich die Sperre während des Wartens, wacht das Gate nicht zu früh auf."""

    clock = _FakeClock()
    holder: dict[str, _RateLimitGate] = {}

    async def extending_sleep(delay: float) -> None:
        await clock.sleep(delay)
        if len(clock.sleeps) == 1:
            # Während des ersten Wartens wird die Sperre verlängert.
            holder["gate"].block(100.0)

    gate = _RateLimitGate(monotonic=clock.monotonic, sleep=extending_sleep)
    holder["gate"] = gate
    gate.block(50.0)

    await gate.wait()

    assert clock.sleeps == [50.0, 100.0], "Nach Verlängerung muss erneut gewartet werden"


# --------------------------------------------------------- Parallelität (Issue #289)


class _UploadTracker:
    """Zählt gleichzeitige Blob-Requests und ihre Ausgänge."""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.started: list[str] = []
        self.start_times: list[float] = []
        self.completed: list[str] = []
        self.cancelled: list[str] = []


class _DelayedBlobResponse(FakeHTTPResponse):
    """Blob-Antwort mit Verzögerung; meldet sich beim Tracker an und ab."""

    def __init__(self, sha: str, delay: float, tracker: _UploadTracker, label: str) -> None:
        super().__init__(201, {"sha": sha})
        self._delay = delay
        self._tracker = tracker
        self._label = label

    async def __aenter__(self) -> _DelayedBlobResponse:
        tracker = self._tracker
        tracker.active += 1
        tracker.max_active = max(tracker.max_active, tracker.active)
        tracker.started.append(self._label)
        tracker.start_times.append(time.monotonic())
        try:
            await asyncio.sleep(self._delay)
        except BaseException:
            tracker.active -= 1
            tracker.cancelled.append(self._label)
            raise
        return self

    async def __aexit__(self, *args: object) -> bool:
        self._tracker.active -= 1
        self._tracker.completed.append(self._label)
        return False


class _RoutingSession:
    """Fake-Session, die Antworten anhand der URL erzeugt (reihenfolgeunabhängig)."""

    def __init__(self, handler: Callable[[str, str, dict[str, Any]], FakeHTTPResponse]) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> FakeHTTPResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        return self._handler(method, url, kwargs)

    def get(self, url: str, **kwargs: Any) -> FakeHTTPResponse:
        return self.request("GET", url, **kwargs)

    async def close(self) -> None:
        return None


def _blob_artifacts(count: int) -> dict[str, bytes]:
    return {
        f"{IMAGES_PATH}/LA/LA{i:04d}/LA{i:04d}-01.jpg": f"bild-{i}".encode()
        for i in range(1, count + 1)
    }


def _blob_test_client(
    artifacts: dict[str, bytes],
    *,
    delays: dict[str, float] | None = None,
    failing: str | None = None,
    tracker: _UploadTracker | None = None,
) -> tuple[GitHubClient, _RoutingSession]:
    """Client mit routierender Session: Blobs verzögert, Tree/Commit/Ref sofort."""

    by_content = {base64.b64encode(data).decode("ascii"): path for path, data in artifacts.items()}
    tracker = tracker or _UploadTracker()
    delays = delays or {}

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeHTTPResponse:
        if url.endswith("/git/blobs"):
            path = by_content[kwargs["json"]["content"]]
            if path == failing:
                # HTTP 400 ist nicht vorübergehend: kein Retry, sofortiger Fehler.
                return FakeHTTPResponse(400, {"message": "kaputt"})
            return _DelayedBlobResponse(f"sha-{path}", delays.get(path, 0.05), tracker, path)
        if url.endswith("/git/trees"):
            return FakeHTTPResponse(201, {"sha": "tree-new"})
        if url.endswith("/git/commits"):
            return FakeHTTPResponse(201, {"sha": "commit-new"})
        return FakeHTTPResponse(200, {"ref": "refs/heads/dev"})

    session = _RoutingSession(handler)
    client = GitHubClient(
        _settings(),
        session=session,  # type: ignore[arg-type]
        retry_delays=(0.0, 0.0),
    )
    return client, session


async def test_blob_uploads_run_in_parallel_with_at_most_two_concurrent() -> None:
    artifacts = _blob_artifacts(10)
    tracker = _UploadTracker()
    client, session = _blob_test_client(artifacts, tracker=tracker)
    changes = [FileChange(path, "added", "image") for path in artifacts]

    commit = await client.async_commit(
        artifacts, changes, head_sha="head", tree_sha="base", message="test"
    )

    assert commit == "commit-new"
    assert sorted(tracker.completed) == sorted(artifacts)
    assert BLOB_UPLOAD_CONCURRENCY == 2, "konservative Drosselung ist fest verdrahtet"
    assert 1 < tracker.max_active <= BLOB_UPLOAD_CONCURRENCY
    blobs = [call for call in session.calls if call["url"].endswith("/git/blobs")]
    assert len(blobs) == 10


async def test_blob_upload_starts_are_spaced_by_the_min_start_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Das globale Startintervall drosselt die Upload-Starts (kleine Zeit)."""

    assert BLOB_UPLOAD_MIN_START_INTERVAL == 0.75, "konservativer Default ist fest verdrahtet"
    interval = 0.2
    monkeypatch.setattr(
        "custom_components.frickeldave_store_syncfd.publish.BLOB_UPLOAD_MIN_START_INTERVAL",
        interval,
    )
    artifacts = _blob_artifacts(4)
    tracker = _UploadTracker()
    client, _session = _blob_test_client(
        artifacts, delays={path: 0.0 for path in artifacts}, tracker=tracker
    )
    changes = [FileChange(path, "added", "image") for path in artifacts]

    await client.async_commit(artifacts, changes, head_sha="head", tree_sha="base", message="test")

    assert len(tracker.start_times) == 4
    gaps = [
        later - earlier
        for earlier, later in zip(tracker.start_times, tracker.start_times[1:], strict=False)
    ]
    # Timer-Auflösung unter Windows kann einige Millisekunden kosten.
    assert all(gap >= interval - 0.05 for gap in gaps), f"Startabstände: {gaps}"
    assert tracker.max_active <= BLOB_UPLOAD_CONCURRENCY


async def test_rate_limit_gate_holds_other_uploads_until_unblocked() -> None:
    """Während einer Rate-Limit-Sperre startet kein anderer Blob-Request.

    Ein Upload trifft auf ein sekundäres Limit (Retry-After 10); die anderen
    parallelen Uploads dürfen während der Sperre keine neuen Requests starten,
    danach geht die Arbeit weiter. Uhr und Gate-Sleep sind gemockt.
    """

    clock = _FakeClock()
    starts: list[tuple[str, float]] = []
    attempts: dict[str, int] = {}
    artifacts = _blob_artifacts(4)
    paths = list(artifacts)
    limited = paths[0]
    by_content = {base64.b64encode(data).decode("ascii"): path for path, data in artifacts.items()}

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeHTTPResponse:
        if url.endswith("/git/blobs"):
            path = by_content[kwargs["json"]["content"]]
            starts.append((path, clock.now))
            attempts[path] = attempts.get(path, 0) + 1
            if path == limited and attempts[path] == 1:
                return FakeHTTPResponse(403, _SECONDARY_LIMIT_BODY, headers={"Retry-After": "10"})
            return FakeHTTPResponse(201, {"sha": f"sha-{path}"})
        if url.endswith("/git/trees"):
            return FakeHTTPResponse(201, {"sha": "tree-new"})
        if url.endswith("/git/commits"):
            return FakeHTTPResponse(201, {"sha": "commit-new"})
        return FakeHTTPResponse(200, {"ref": "refs/heads/dev"})

    client = GitHubClient(
        _settings(),
        session=_RoutingSession(handler),  # type: ignore[arg-type]
        retry_delays=(0.0, 0.0),
    )
    _with_fake_gate(client, clock)
    changes = [FileChange(path, "added", "image") for path in paths]

    commit = await client.async_commit(
        artifacts, changes, head_sha="head", tree_sha="base", message="test"
    )

    assert commit == "commit-new"
    assert attempts[limited] == 2, "der limitierte Upload wird nach der Sperre wiederholt"
    assert clock.sleeps, "das Gate muss die Sperrzeit tatsächlich abwarten"
    # Kein Request-Start strikt innerhalb der Sperrzeit (0, 10): Starts liegen
    # vor der Sperre (Zeit 0) oder nach ihrem Ablauf (Zeit >= 10).
    assert all(t == 0.0 or t >= 10.0 for _, t in starts), starts
    assert any(t >= 10.0 for _, t in starts), "nach der Sperre muss die Arbeit weitergehen"
    assert {path for path, _ in starts} == set(paths)


async def test_tree_order_matches_changes_despite_different_response_times() -> None:
    artifacts = _blob_artifacts(6)
    paths = list(artifacts)
    # Die erste Datei antwortet am langsamsten: Die Abschlussreihenfolge der
    # Uploads weicht dadurch von der changes-Reihenfolge ab.
    delays = {path: 0.30 - 0.05 * index for index, path in enumerate(paths)}
    tracker = _UploadTracker()
    client, session = _blob_test_client(artifacts, delays=delays, tracker=tracker)
    removed = f"{IMAGES_PATH}/LA/LA9999/LA9999-01.jpg"
    unchanged = f"{IMAGES_PATH}/LA/LA8888/LA8888-01.jpg"
    changes: list[FileChange] = []
    for index, path in enumerate(paths):
        changes.append(FileChange(path, "added", "image"))
        if index == 1:
            changes.append(FileChange(removed, "removed", "image"))
        if index == 2:
            changes.append(FileChange(unchanged, "unchanged", "image"))

    await client.async_commit(artifacts, changes, head_sha="head", tree_sha="base", message="test")

    assert tracker.completed[0] != paths[0], "Testvoraussetzung: abweichende Antwortzeiten"
    tree_call = next(call for call in session.calls if call["url"].endswith("/git/trees"))
    entries = tree_call["json"]["tree"]
    expected_order = [change.path for change in changes if change.status != "unchanged"]
    assert [entry["path"] for entry in entries] == expected_order
    by_path = {entry["path"]: entry for entry in entries}
    assert by_path[removed]["sha"] is None, "Entfernungen bleiben sha=None"
    assert unchanged not in by_path, "Unverändertes erscheint nicht im Tree"
    for path in paths:
        assert by_path[path]["sha"] == f"sha-{path}", "SHA muss zum eigenen Pfad gehören"


async def test_blob_upload_error_cancels_all_running_tasks() -> None:
    artifacts = _blob_artifacts(6)
    paths = list(artifacts)
    failing = paths[0]
    tracker = _UploadTracker()
    client, session = _blob_test_client(
        artifacts,
        delays={path: 5.0 for path in paths if path != failing},
        failing=failing,
        tracker=tracker,
    )
    changes = [FileChange(path, "added", "image") for path in paths]

    with pytest.raises(SyncError) as err:
        await client.async_commit(
            artifacts, changes, head_sha="head", tree_sha="base", message="test"
        )

    assert err.value.code == "github_failed"
    assert "HTTP 400" in err.value.message
    assert tracker.active == 0, "kein Upload darf im Hintergrund weiterlaufen"
    assert tracker.cancelled, "laufende Uploads müssen abgebrochen und abgewartet werden"
    assert not any(call["url"].endswith("/git/trees") for call in session.calls)


async def test_commit_logs_stages_without_token(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    artifacts = _blob_artifacts(3)
    client, _session = _blob_test_client(artifacts)
    changes = [FileChange(path, "added", "image") for path in artifacts]

    await client.async_commit(artifacts, changes, head_sha="head", tree_sha="base", message="test")

    assert TOKEN not in caplog.text
    assert "Commit auf dev begonnen: 3 Blob-Uploads" in caplog.text
    assert "Blob-Upload gestartet:" in caplog.text
    assert "Blob-Upload beendet:" in caplog.text
    assert "Commit auf dev abgeschlossen" in caplog.text


# --------------------------------------------------------------------------- Timeout (Issue #289)


async def test_publish_timeout_raises_structured_error_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.frickeldave_store_syncfd.publish.PUBLISH_TIMEOUT", 0.05)

    class _SlowGitHub(FakeGitHub):
        async def async_read_tree(self, branch: str | None = None) -> RemoteTree:
            await asyncio.sleep(5.0)
            return await super().async_read_tree(branch)

    facade = _facade()
    fake = _SlowGitHub()
    service = _service(facade, fake)

    with pytest.raises(SyncError) as err:
        await service.async_publish("dev")

    assert err.value.code == "publish_timeout"
    assert err.value.status == 504
    message = err.value.message
    assert "abgebrochen" in message
    assert "kann bereits erfolgt sein" in message, "Meldung darf nichts beschönigen"
    assert "Home-Assistant-Log" in message
    assert "dev" in message, "Der betroffene Branch muss genannt werden"
    assert fake.closed is True, "async_close muss trotz Timeout zuverlässig laufen"
    assert fake.commits == []


async def test_dry_run_timeout_does_not_claim_a_possible_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.frickeldave_store_syncfd.publish.PUBLISH_TIMEOUT", 0.05)

    class _SlowGitHub(FakeGitHub):
        async def async_read_tree(self, branch: str | None = None) -> RemoteTree:
            await asyncio.sleep(5.0)
            return await super().async_read_tree(branch)

    fake = _SlowGitHub()
    service = _service(_facade(), fake)

    with pytest.raises(SyncError) as err:
        await service.async_publish("dev", dry_run=True)

    assert err.value.code == "publish_timeout"
    assert err.value.status == 504
    assert "Es wurden keine Daten geschrieben" in err.value.message
    assert "Commit" not in err.value.message
    assert fake.closed is True
    assert fake.commits == []


def test_publish_timeout_default_is_nine_minutes_with_status_504() -> None:
    assert PUBLISH_TIMEOUT == 540
    assert SyncError("x", code="publish_timeout").status == 504


async def test_publish_logs_stages_without_token(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    facade = _facade()
    service = _service(facade, FakeGitHub())

    await service.async_publish("dev")

    assert TOKEN not in caplog.text
    assert "Veröffentlichung gestartet: Ziel dev" in caplog.text
    assert "Export bereit:" in caplog.text
    assert "Vergleich mit dev:" in caplog.text


# --------------------------------------------------------------------------- Feature


async def test_publish_without_token_is_unavailable(hass: HomeAssistant) -> None:
    await _setup_entry(hass, token="")
    result = await _call(hass, "publish", {"target": "dev"}, _facade())

    assert result.status == 409
    assert result.error["code"] == "feature_unavailable"
    assert "kein GitHub-Token" in result.error["message"]


async def test_publish_feature_requires_app_admin(hass: HomeAssistant) -> None:
    await _setup_entry(hass, token=TOKEN)
    facade = _facade(roles={"product"})

    result = await _call(hass, "publish", {"target": "dev"}, facade)

    assert result.status == 403
    assert result.error["code"] == "forbidden"


@pytest.mark.parametrize(
    ("payload", "fragment"),
    [
        ({}, "target"),
        ({"target": "staging"}, "target"),
        ({"target": "dev", "dry_run": "ja"}, "dry_run"),
        ({"target": "dev", "allow_empty": 1}, "allow_empty"),
        ({"target": "dev", "confirm_removals": "ja"}, "confirm_removals"),
        ({"target": "dev", "message": 5}, "message"),
        ({"target": "dev", "unbekannt": True}, "Unbekannte Felder"),
    ],
)
async def test_publish_payload_validation_returns_400(
    hass: HomeAssistant, payload: dict[str, Any], fragment: str
) -> None:
    await _setup_entry(hass, token=TOKEN)

    result = await _call(hass, "publish", payload, _facade())

    assert result.status == 400
    assert result.error["code"] == "validation_error"
    assert fragment in result.error["message"]


def _api() -> Any:
    from custom_components.frickeldave_store_syncfd.base_api import api_from_module

    return api_from_module(fake_base.build_module())


def _features(fake: FakeGitHub) -> dict[str, Any]:
    from custom_components.frickeldave_store_syncfd.features import build_features

    return build_features(_api(), _settings, client_factory=lambda _settings: fake)


def test_publish_feature_exposes_the_configured_targets() -> None:
    feature = _features(FakeGitHub())["publish"]

    assert feature.panel_data == {
        "targets": [
            {"branch": "dev", "label": "Preview", "badge": "Pre"},
            {"branch": "main", "label": "Produktion", "badge": "Pro"},
        ]
    }


async def _invoke(fake: FakeGitHub, payload: dict[str, Any], facade: FakeFacade) -> Any:
    feature = _features(fake)["publish"]
    return await feature.handler(
        fake_base.FeatureRequest("publish", payload, "user-1", "Test", facade)
    )


async def test_publish_handler_returns_the_plan_and_no_token() -> None:
    facade = _facade()
    fake = FakeGitHub()

    response = await _invoke(fake, {"target": "dev", "dry_run": True}, facade)

    payload = dict(response.payload)
    assert response.status == 200
    assert payload["dry_run"] is True
    assert payload["counts"]["total"] == 3
    assert payload["repository"] == "Frickeldave/frickeldave.github.io"
    assert TOKEN not in json.dumps(payload)
    assert "token" not in json.dumps(payload)


async def test_publish_handler_maps_removal_guard_to_409() -> None:
    facade = _facade()
    remote = {CATALOG_PATH: "alter-katalog"}
    for index in range(1, 21):
        article = f"LAOL{index:02d}"
        remote[f"{IMAGES_PATH}/LA/{article}/{article}-01.jpg"] = f"alt-{index}"
    fake = FakeGitHub(remote=remote)

    with pytest.raises(fake_base.ExtensionError) as err:
        await _invoke(fake, {"target": "dev"}, facade)

    assert err.value.code == "publish_removals_blocked"
    assert err.value.status == 409
    assert fake.commits == []


async def test_publish_handler_without_token_raises_extension_error() -> None:
    from custom_components.frickeldave_store_syncfd.features import build_features

    api = _api()
    feature = build_features(
        api,
        lambda: SyncSettings.from_mapping({"publish_targets": "dev:Preview"}),
        client_factory=lambda _s: FakeGitHub(),
    )["publish"]

    with pytest.raises(fake_base.ExtensionError) as err:
        await feature.handler(
            fake_base.FeatureRequest("publish", {"target": "dev"}, "user", "Test", _facade())
        )

    assert err.value.code == "publish_token_missing"
    assert err.value.status == 400


async def test_publish_logs_without_the_token(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    await _setup_entry(hass, token=TOKEN)
    caplog.set_level(logging.DEBUG)
    facade = _facade()
    service = _service(facade, FakeGitHub())

    await service.async_publish("dev", dry_run=True)

    assert TOKEN not in caplog.text


# --------------------------------------------------------------------------- Kleinkram


def test_settings_use_the_frickeldave_defaults() -> None:
    settings = SyncSettings()

    assert settings.repository == "Frickeldave/frickeldave.github.io"
    assert settings.default_branch == "main"
    assert [target.branch for target in settings.target_list()] == ["main"]
    assert settings.target_for("main").label == "Produktion"
    assert settings.catalog_url == "https://frickeldave.de/data/handmade.json"
    assert VERSION == "0.2.2"
