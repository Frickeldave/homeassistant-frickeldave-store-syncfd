"""Veröffentlichung des Website-Katalogs auf konfigurierte Zielbranches.

Der Store wird ausschließlich über die Fassade angefasst:
:meth:`~custom_components.frickeldave_store.extension.StoreFacade.async_build_export`
liefert Katalogbytes und Bildartefakte im Speicher, Produkte kommen aus
``async_products``. Es gibt keinen Dateisystemzugriff und keinen Import von
Interna der Basis.

Jedes Publish-Ziel besteht aus einem Branch und einem Anzeigenamen. Bericht,
Vergleich und Commit verwenden denselben Branch; der Push löst die im
Website-Repository konfigurierten Actions aus. Home Assistant muss dafür keine
Workflow-Namen kennen.

Alle schreibenden Aufrufe liegen hinter ``if dry_run`` bzw. hinter dem
Änderungsvergleich. Ein Dry-Run liest ausschließlich (Branch, Baum, ggf. den
entfernten Katalog) und berührt weder Store noch Repository.

Vorübergehende GitHub-Fehler (Timeouts, ``aiohttp.ClientError`` sowie HTTP
500/502/503/504) werden bis zu :data:`RETRY_ATTEMPTS` Mal versucht. Ausgenommen
ist allein das abschließende ``PATCH git/refs/heads/<branch>``: ein Retry könnte
den Branch nach einem verlorenen Erfolg erneut verschieben.

Rate-Limits werden von echten Auth-Fehlern unterschieden: HTTP 429 sowie HTTP 403
mit Rate-Limit-Hinweis (Text oder ``X-RateLimit-Remaining: 0``) melden
``github_rate_limited`` (HTTP 429) statt ``github_unauthorized``. Ein gemeinsames
Gate pro Client sperrt dann alle Request-Versuche (JSON und Bytes, auch die
anderen Blob-Uploads), bis die Server-Wartezeit (``Retry-After``/
``X-RateLimit-Reset``, vollständig und ohne Kappung, sonst konservativer
Fallback) abgelaufen ist; begrenzt wird insgesamt durch :data:`RETRY_ATTEMPTS`
und das Gesamt-Timeout, ohne Endlosschleife.

Die Blob-Uploads eines Commits laufen mit höchstens
:data:`BLOB_UPLOAD_CONCURRENCY` parallelen Requests und einem globalen
Mindest-Startintervall von :data:`BLOB_UPLOAD_MIN_START_INTERVAL` Sekunden; die
Reihenfolge der Tree-Einträge bleibt dabei exakt die changes-Reihenfolge. Ein
serverseitiger Gesamt-Timeout von :data:`PUBLISH_TIMEOUT` Sekunden bricht die
Veröffentlichung mit dem Fehlercode ``publish_timeout`` ab – zu diesem Zeitpunkt
kann ein Commit bereits erfolgt sein, die Meldung sagt das ehrlich.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol, TypeVar
from urllib.parse import quote, unquote

import aiohttp

from .const import CATALOG_PATH, CATEGORIES, IMAGES_PATH
from .errors import SyncError
from .settings import SyncSettings

_LOGGER = logging.getLogger(__name__)

GITHUB_API_URL: Final = "https://api.github.com"
GITHUB_TIMEOUT: Final = 30
MAX_MESSAGE_LENGTH: Final = 200
#: Obergrenze der Fehlerdetails in Meldungen und Logs (eine Zeile, ohne Token).
MAX_ERROR_DETAIL_LENGTH: Final = 200

#: Vorübergehende Fehler: Wiederholung ist hier sinnvoll (Issue #289).
RETRY_ATTEMPTS: Final = 3
RETRY_BACKOFF: Final[tuple[float, ...]] = (0.5, 1.5)
RETRY_STATUSES: Final[tuple[int, ...]] = (500, 502, 503, 504)

#: Maximale Zahl gleichzeitig laufender Blob-Uploads während eines Commits.
#: Konservativ gewählt, um sekundäre GitHub-Rate-Limits nicht auszulösen.
BLOB_UPLOAD_CONCURRENCY: Final = 2
#: Globales Mindestintervall zwischen den Starts zweier Blob-Uploads
#: (Sekunden), über alle Uploads eines Commits hinweg. Drosselt den
#: Anfrage-Druck zusätzlich zur Parallelitätsgrenze. In Tests auf 0 setzbar.
BLOB_UPLOAD_MIN_START_INTERVAL: Final = 0.75
#: Ab dieser Payload-Größe wird die CPU-lastige Base64-Erzeugung über
#: :func:`asyncio.to_thread` aus der Event-Loop verlagert.
BLOB_TO_THREAD_MIN_BYTES: Final = 256 * 1024
#: Serverseitiger Gesamt-Timeout für :meth:`PublishService.async_publish`
#: (9 Minuten; das Panel wartet mit 600000 ms etwas länger).
PUBLISH_TIMEOUT: Final = 540

#: Konservative Wartezeit für Rate-Limit-Retries, wenn GitHub keine
#: Wartezeit nennt (Sekunden). Die Server-Angabe (Retry-After /
#: X-RateLimit-Reset) wird immer vollständig beachtet; begrenzen tun insgesamt
#: :data:`RETRY_ATTEMPTS` und das Gesamt-Timeout :data:`PUBLISH_TIMEOUT`.
RATE_LIMIT_FALLBACK_DELAY: Final = 60.0
#: Ehrliche Meldung bei ausgeschöpftem Rate-Limit: vorübergehendes Limit,
#: kein Token-Rechteproblem.
RATE_LIMIT_MESSAGE: Final = (
    "GitHub hat vorübergehend das Rate-Limit erreicht (zu viele Anfragen in "
    "kurzer Zeit) – das ist kein Problem mit dem Token oder seinen Rechten. "
    "Bitte einige Minuten warten und vor einem erneuten Versuch das HA-Log "
    "und den GitHub-Branch prüfen."
)

_T = TypeVar("_T")
#: Obergrenze für die Dateiliste in der Antwort (Zählungen bleiben vollständig).
MAX_CHANGE_ENTRIES: Final = 500
#: Status ohne Body: hier ist ``None`` das korrekte Ergebnis, nicht ein Fehler.
NO_BODY_STATUSES: Final[tuple[int, ...]] = (204, 205, 304)

DEFAULT_COMMIT_MESSAGE: Final = "chore(catalog): Katalog aus Home Assistant veröffentlicht (#289)"

#: Löschschutz: mehr entfernte Bilder als diese Zahl gelten als Unfall.
REMOVAL_GUARD_MAX_FILES: Final = 10
#: Löschschutz: mehr als ein Drittel des bestehenden Bildbestands gilt als Unfall.
REMOVAL_GUARD_SHARE: Final = 3
#: Kleinere, offensichtlich gezielte Löschungen werden nie blockiert.
REMOVAL_GUARD_MIN_FILES: Final = 3

STATUS_ADDED: Final = "added"
STATUS_CHANGED: Final = "changed"
STATUS_REMOVED: Final = "removed"
STATUS_UNCHANGED: Final = "unchanged"
FILE_STATUSES: Final[tuple[str, ...]] = (
    STATUS_ADDED,
    STATUS_CHANGED,
    STATUS_REMOVED,
    STATUS_UNCHANGED,
)

KIND_CATALOG: Final = "catalog"
KIND_IMAGE: Final = "image"

#: Endung einer Bilddatei, wie sie in Store und Website vorkommt.
IMAGE_SUFFIX_PATTERN: Final = r"(?:jpg|jpeg|png|webp|gif)"
#: Nummer im Bildnamen eines Produkts (``<artikelnummer>-NN``).
_IMAGE_NUMBER_RE: Final = re.compile(r"-(\d{2})(?:\.[A-Za-z]+)$")

#: Verwaltete Produktbilder: ``<kategorie>/<artikelnummer>/<artikelnummer>-NN.<endung>``.
#: Die Artikelnummer muss mit ihrer Kategorie beginnen, jede Tiefe darunter ist
#: fremd (z. B. ``3dmodels/…``) und wird nie als verwaltet betrachtet.
_CATEGORY_PATTERN: Final = "|".join(re.escape(category) for category in CATEGORIES)
_MANAGED_IMAGE_RE: Final = re.compile(
    rf"^{re.escape(IMAGES_PATH)}"
    rf"/(?P<category>{_CATEGORY_PATTERN})"
    rf"/(?P<article>(?P=category)[A-Z0-9]{{1,5}})"
    rf"/(?P=article)-\d{{2}}\.{IMAGE_SUFFIX_PATTERN}$"
)

EMPTY_CATALOG_MESSAGE: Final = (
    "Der lokale Store enthält keine Produkte. Eine Veröffentlichung würde den "
    "kompletten Website-Katalog löschen. Bitte zuerst Produkte importieren oder "
    "anlegen. Ein bewusstes Leeren ist nur mit allow_empty möglich."
)


def _error(code: str, message: str) -> SyncError:
    return SyncError(message, code=code)


def _one_line(value: Any, *, limit: int = MAX_ERROR_DETAIL_LENGTH) -> str:
    """Text auf eine Zeile und ``limit`` Zeichen begrenzen (Logs, Meldungen)."""

    return " ".join(str(value or "").split())[:limit].strip()


#: Pfadmarker für 404-Meldungen (Issue #289).
_REF_PATH_MARKERS: Final = ("/git/ref/", "/git/refs/")


def _with_leading_slash(path: str) -> str:
    """Pfad normalisieren: ``_request_path`` liefert ihn ohne führenden Slash."""

    return "/" + path.lstrip("/")


def _safe_label(value: Any, fallback: str) -> str:
    """Konfigurationswert einzeilig und begrenzt in eine Meldung übernehmen."""

    return _one_line(value) or fallback


def _branch_from_ref_path(path: str) -> str:
    """Branch aus ``git/ref/heads/<branch>`` lesen statt ihn zu raten."""

    normalised = _with_leading_slash(path)
    for marker in _REF_PATH_MARKERS:
        index = normalised.find(marker)
        if index < 0:
            continue
        remainder = unquote(normalised[index + len(marker) :]).strip("/")
        for namespace in ("heads/", "tags/"):
            if remainder.startswith(namespace):
                remainder = remainder[len(namespace) :]
                break
        return _one_line(remainder)
    return ""


def _ref_not_found_message(repository: str, branch: str) -> str:
    """404 auf ``git/ref``: Repository, Branch und Contents-Recht nennen."""

    repo = _safe_label(repository, "(nicht konfiguriert)")
    target = _safe_label(branch, "(nicht bekannt)")
    return (
        f"Repository „{repo}“ oder Branch „{target}“ nicht gefunden (HTTP 404). "
        "Bitte Branch-Namen und das Token-Recht „Contents: Read and write“ prüfen."
    )


class _TransientGitHubError(Exception):
    """Vorübergehender GitHub-Fehler: ein erneuter Versuch ist erlaubt."""

    def __init__(self, error: SyncError, *, retry_after: float | None = None) -> None:
        super().__init__(error.message)
        self.error = error
        #: Vom Server vorgegebene Wartezeit bei Rate-Limits; ``None`` bedeutet
        #: Standard-Backoff aus ``retry_delays``.
        self.retry_after = retry_after


def _is_rate_limit_response(body: Any, headers: Mapping[str, str] | None) -> bool:
    """Primäres oder sekundäres GitHub-Rate-Limit erkennen (Text und/oder Header).

    Sekundäre Limits melden sich als 403 mit Text wie „You have exceeded a
    secondary rate limit …“; primäre Limits als 403/429 mit
    ``X-RateLimit-Remaining: 0``. Echte Rechte-Fehler (403 ohne solche
    Hinweise) bleiben ``github_unauthorized``.
    """

    if headers:
        remaining = headers.get("X-RateLimit-Remaining")
        if remaining is not None and remaining.strip() == "0":
            return True
    if isinstance(body, dict):
        return "rate limit" in str(body.get("message", "")).lower()
    return False


class _RateLimitGate:
    """Gemeinsame Rate-Limit-Sperre für alle Requests eines GitHubClient.

    Antwortet irgendein Request mit einem Rate-Limit, setzt :meth:`block` die
    Sperrzeit global; vor jedem Request-Versuch warten alle Tasks in
    :meth:`wait` darauf – auch die anderen parallelen Blob-Uploads. Die
    Warteschleife prüft die Sperrzeit nach jedem Aufwachen erneut, damit eine
    zwischenzeitlich verlängerte Sperre nicht durch zu frühes Aufwachen
    umgangen wird. Begrenzt wird insgesamt durch :data:`RETRY_ATTEMPTS` und
    das Gesamt-Timeout; die Server-Wartezeit selbst wird nie gekappt.
    """

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        # Uhr und Sleep sind injizierbar, damit Tests ohne echte Wartezeiten
        # prüfen können, welche Sperrzeit tatsächlich angesteuert wird.
        self._monotonic = monotonic
        self._sleep = sleep
        self._blocked_until = 0.0

    async def wait(self) -> None:
        """Blockiert, bis die gemeinsame Sperrzeit abgelaufen ist."""

        while True:
            delay = self._blocked_until - self._monotonic()
            if delay <= 0:
                return
            await self._sleep(delay)

    def block(self, delay: float) -> None:
        """Setzt oder verlängert die globale Sperrzeit um ``delay`` Sekunden.

        Bewusst synchron und ohne Await: Der Aufruf ist damit atomar
        gegenüber anderen Tasks; eine bereits weiter entfernte Sperrzeit
        wird nie verkürzt.
        """

        until = self._monotonic() + max(delay, 0.0)
        if until > self._blocked_until:
            self._blocked_until = until


def normalise_message(value: Any) -> str:
    """Commit-Nachricht prüfen und trimmen (max. :data:`MAX_MESSAGE_LENGTH`)."""

    if value is None:
        return ""
    if not isinstance(value, str):
        raise _error("validation_error", "message muss eine Zeichenkette sein.")
    text = value.strip()
    if len(text) > MAX_MESSAGE_LENGTH:
        raise _error(
            "validation_error",
            f"message ist zu lang (max. {MAX_MESSAGE_LENGTH} Zeichen).",
        )
    return text


def publish_removal_guard(removed: int, existing: int) -> bool:
    """Löschschutz: erkennt einen Lauf, der den Bildbestand massenhaft entfernt.

    ``removed`` sind die entfernten Bilder, ``existing`` der bestehende
    Bildbestand des Zielbranches. Blockiert wird, wenn mehr als
    :data:`REMOVAL_GUARD_MAX_FILES` Bilder verschwinden oder mehr als ein Drittel
    des Bestands. Gezielte Einzellöschungen bleiben möglich.
    """

    if removed < REMOVAL_GUARD_MIN_FILES:
        return False
    if removed > REMOVAL_GUARD_MAX_FILES:
        return True
    return existing > 0 and removed * REMOVAL_GUARD_SHARE > existing


def removal_guard_message(removed: int, existing: int) -> str:
    return (
        f"Die Veröffentlichung würde {removed} von {existing} vorhandenen Bildern "
        "löschen. Das sieht nach einem Fehler aus (unvollständiger Store oder falsche "
        "Zuordnung). Bitte zuerst den Dry-Run prüfen. Wenn die Löschung gewollt ist, "
        "den Vorgang ausdrücklich mit confirm_removals bestätigen."
    )


def empty_catalog_warning(*, allow_empty: bool, dry_run: bool) -> str:
    if dry_run:
        return (
            "Der lokale Store enthält keine Produkte. Ein Veröffentlichen würde den "
            "Website-Katalog vollständig leeren."
        )
    if allow_empty:
        return (
            "Der lokale Store enthält keine Produkte. Der Website-Katalog wurde bewusst "
            "geleert (allow_empty)."
        )
    return EMPTY_CATALOG_MESSAGE


def _summary_with_warning(summary: str, warning: str | None) -> str:
    return f"{summary} Hinweis: {warning}" if warning else summary


def _has_changes(counts: dict[str, int]) -> bool:
    """Der Bericht enthält genau dann Änderungen, wenn Dateien hinzukommen,
    wechseln oder verschwinden."""

    return bool(counts[STATUS_ADDED] or counts[STATUS_CHANGED] or counts[STATUS_REMOVED])


def _require_complete_tree(tree: RemoteTree) -> None:
    """Abgeschnittene Bäume verfälschen jeden Vergleich."""

    if tree.truncated:  # pragma: no cover - nur bei sehr großen Repositories
        raise _error(
            "github_failed",
            "Der Dateibaum des Repositorys ist zu groß für einen Vergleich.",
        )


def _decoded_or_empty(raw: bytes) -> dict[str, Any]:
    """Fehlerantwort-Body für ``_raise_for_status``; kaputtes JSON zählt als leer."""

    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _as_mapping(value: Any, message: str) -> dict[str, Any]:
    """Antwort als Objekt erwarten: nie ``AttributeError`` auf ``None``/Listen."""

    if not isinstance(value, dict):
        raise _error("github_failed", message)
    return value


@dataclass(slots=True)
class RemoteTree:
    """Kopf-Commit und Blob-SHAs des Ziel-Branches."""

    head_sha: str
    tree_sha: str
    blobs: dict[str, str] = field(default_factory=dict)
    truncated: bool = False


@dataclass(slots=True)
class FileChange:
    """Eine Datei im Veröffentlichungs-Diff."""

    path: str
    status: str
    kind: str
    article_number: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "status": self.status,
            "kind": self.kind,
            "articleNumber": self.article_number,
        }


def blob_sha(data: bytes) -> str:
    """Git-Blob-SHA (sha1 über ``blob <größe>\\0`` plus Inhalt)."""

    header = f"blob {len(data)}\0".encode()
    return hashlib.sha1(header + data).hexdigest()  # noqa: S324 - Git verlangt SHA-1


async def _blob_payload(data: bytes) -> dict[str, Any]:
    """Base64-Payload für ``POST git/blobs``.

    Große Bildpayloads werden über :func:`asyncio.to_thread` kodiert, damit die
    CPU-lastige Base64-Erzeugung die Event-Loop nicht blockiert. Kleine
    Payloads bleiben synchron, damit das Request-Verhalten unverändert ist.
    """

    def _encode() -> dict[str, Any]:
        return {
            "content": base64.b64encode(data).decode("ascii"),
            "encoding": "base64",
        }

    if len(data) >= BLOB_TO_THREAD_MIN_BYTES:
        return await asyncio.to_thread(_encode)
    return _encode()


# --------------------------------------------------------------------------- Bilder


def _image_name(image: Any) -> str:
    return str(getattr(image, "name", "") or "")


def ordered_images(product: Any) -> list[Any]:
    """Bilder in Veröffentlichungsreihenfolge: Hauptbild zuerst, Rest nach Namen."""

    images = list(getattr(product, "images", ()) or ())
    main = [image for image in images if getattr(image, "is_main", False)]
    rest = sorted(
        (image for image in images if not getattr(image, "is_main", False)),
        key=_image_name,
    )
    ordered = main[:1] + rest
    if not ordered:
        ordered = sorted(images, key=_image_name)
    return ordered


def _own_image_number(product: Any, image: Any) -> int | None:
    prefix = f"{getattr(product, 'article_number', '')}-"
    name = _image_name(image)
    if not name.startswith(prefix):
        return None
    match = _IMAGE_NUMBER_RE.search(name)
    if match is None:
        return None
    number = int(match.group(1))
    return number if 1 <= number <= 99 else None


def _free_image_number(used: set[int]) -> int:
    for candidate in range(1, 100):
        if candidate not in used:
            return candidate
    raise _error("publish_failed", "Kein freier Bildnummernbereich verfügbar.")


def published_image_names(product: Any) -> list[tuple[Any, str]]:
    """Dateiname je veröffentlichtem Bild – stabil über Veröffentlichungen hinweg.

    Das Hauptbild erhält immer ``-01``: die Website zeigt das lexikografisch erste
    Bild eines Produkts als Hauptbild. Alle übrigen Bilder behalten ihre eigene
    Nummer aus dem Store, solange sie frei ist. Dadurch bleiben die Dateinamen
    gleich, solange dasselbe Bild im Produkt bleibt; nur ein neues Hauptbild oder
    eine echte Nummernkollision verschiebt einzelne Namen.
    """

    article_number = str(getattr(product, "article_number", ""))
    used: set[int] = set()
    names: list[tuple[Any, str]] = []
    for position, image in enumerate(ordered_images(product)):
        suffix = Path(_image_name(image)).suffix.casefold() or ".jpg"
        number = 1 if position == 0 else _own_image_number(product, image)
        if number is None or number in used:
            number = _free_image_number(used)
        used.add(number)
        names.append((image, f"{article_number}-{number:02d}{suffix}"))
    return names


def _posix_join(*parts: str) -> str:
    return "/".join(part.strip("/") for part in parts if part and part.strip("/"))


def build_artifacts(bundle: Any, products: Sequence[Any]) -> dict[str, bytes]:
    """Veröffentlichungssatz aus dem Exportbündel der Fassade bauen (read-only).

    Die Fassade liefert Bilder unter ihrem Store-Namen. Veröffentlicht werden sie
    unter dem stabilen Namen aus :func:`published_image_names`. Fehlt ein Bild im
    Bündel (unlesbar oder verschwunden), bricht die Veröffentlichung mit einem
    fachlichen Fehler ab: ein unvollständiger Bildsatz würde sonst still Bilder
    aus dem Website-Katalog entfernen.
    """

    catalog_path = str(getattr(bundle, "catalog_path", CATALOG_PATH))
    images_path = str(getattr(bundle, "images_path", IMAGES_PATH))
    available = {
        str(getattr(artifact, "path", "")): bytes(getattr(artifact, "data", b""))
        for artifact in getattr(bundle, "artifacts", ())
        if getattr(artifact, "kind", "") == KIND_IMAGE
    }
    artifacts: dict[str, bytes] = {catalog_path: bytes(getattr(bundle, "catalog_bytes", b""))}
    problems: list[str] = []
    for product in sorted(products, key=lambda item: str(getattr(item, "article_number", ""))):
        if getattr(product, "archived", False):
            continue
        article_number = str(getattr(product, "article_number", ""))
        category = str(getattr(product, "category", ""))
        for image, target_name in published_image_names(product):
            source = _posix_join(images_path, article_number, _image_name(image))
            data = available.get(source)
            if data is None:
                problems.append(f"{article_number}/{_image_name(image)} (fehlt)")
                continue
            artifacts[_posix_join(images_path, category, article_number, target_name)] = data
    if problems:
        preview = ", ".join(problems[:3])
        more = "" if len(problems) <= 3 else f" und {len(problems) - 3} weitere"
        if len(problems) == 1:
            detail = f"Eine Bilddatei fehlt oder ist nicht lesbar: {problems[0]}."
        else:
            detail = f"{len(problems)} Bilddateien fehlen oder sind nicht lesbar: {preview}{more}."
        raise _error(
            "publish_artifacts_unavailable",
            f"{detail} Bitte die betroffenen Bilder erneut hochladen oder aus dem "
            "Produkt entfernen und erneut veröffentlichen.",
        )
    return artifacts


def _article_from_path(path: str) -> str:
    if path == CATALOG_PATH:
        return ""
    parts = Path(path).parts
    return parts[-2] if len(parts) >= 2 else ""


def _is_managed_path(path: str) -> bool:
    """Gehört der Pfad zu den Dateien, die diese Integration verantwortet?

    Nur der Katalog und Produktbilder im Muster
    ``src/assets/handmade/<Kategorie>/<Artikelnummer>/<Artikelnummer>-NN.<Endung>``.
    Alles andere unterhalb von ``src/assets/handmade`` gehört der Website selbst –
    etwa die 3D-Modellquellen unter ``3dmodels/`` oder ``.gitkeep`` – und darf
    niemals als entfernt gelten, weil eine Veröffentlichung sie sonst löscht.
    """

    return path == CATALOG_PATH or _MANAGED_IMAGE_RE.match(path) is not None


def _managed_image_paths(paths: Iterable[str]) -> list[str]:
    return [path for path in paths if path != CATALOG_PATH and _is_managed_path(path)]


def diff_artifacts(local: Mapping[str, bytes], remote: Mapping[str, str]) -> list[FileChange]:
    """Dateien vergleichen; nur verwaltete Pfade gelten als ``removed``."""

    changes: list[FileChange] = []
    for path in sorted(local):
        kind = KIND_CATALOG if path == CATALOG_PATH else KIND_IMAGE
        article = _article_from_path(path)
        remote_sha = remote.get(path)
        if remote_sha is None:
            status = STATUS_ADDED
        elif remote_sha == blob_sha(local[path]):
            status = STATUS_UNCHANGED
        else:
            status = STATUS_CHANGED
        changes.append(FileChange(path, status, kind, article))
    for path in sorted(remote):
        if path in local or not _is_managed_path(path):
            continue
        kind = KIND_CATALOG if path == CATALOG_PATH else KIND_IMAGE
        changes.append(FileChange(path, STATUS_REMOVED, kind, _article_from_path(path)))
    return changes


def _status_counts(changes: Iterable[FileChange]) -> dict[str, int]:
    counts = {status: 0 for status in FILE_STATUSES}
    for change in changes:
        counts[change.status] = counts.get(change.status, 0) + 1
    counts["total"] = sum(value for key, value in counts.items() if key != "total")
    return counts


def _catalog_products(raw: bytes | None) -> dict[str, dict[str, Any]]:
    if not raw:
        return {}
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return {}
    entries = document.get("products") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("articleNumber"):
            result[str(entry["articleNumber"])] = entry
    return result


def diff_products(local_catalog: bytes, remote_catalog: bytes | None) -> dict[str, int]:
    """Produkt-Diff über Artikelnummern (Grundlage für „was würde sich ändern“)."""

    local = _catalog_products(local_catalog)
    remote = _catalog_products(remote_catalog)
    counts = {"added": 0, "changed": 0, "removed": 0, "unchanged": 0, "total": len(local)}
    for article, entry in local.items():
        if article not in remote:
            counts["added"] += 1
        elif remote[article] != entry:
            counts["changed"] += 1
        else:
            counts["unchanged"] += 1
    counts["removed"] = sum(1 for article in remote if article not in local)
    return counts


def unchanged_product_counts(local_catalog: bytes) -> dict[str, int]:
    """Produktzähler für einen byte-identischen Katalog.

    Gleiche Katalogbytes bedeuten zwangsläufig gleiche Produkte: es kann weder
    etwas hinzugekommen, geändert noch entfernt worden sein. Der Remote-Katalog
    muss dafür nicht gelesen werden.
    """

    total = len(_catalog_products(local_catalog))
    return {
        "added": 0,
        "changed": 0,
        "removed": 0,
        "unchanged": total,
        "total": total,
    }


def diff_images(changes: Iterable[FileChange], local_total: int) -> dict[str, int]:
    counts = {"added": 0, "changed": 0, "removed": 0, "unchanged": 0, "total": local_total}
    for change in changes:
        if change.kind == KIND_IMAGE:
            counts[change.status] += 1
    return counts


# --------------------------------------------------------------------------- GitHub


class GitHubClientProtocol(Protocol):
    """Von :class:`PublishService` genutzte GitHub-Operationen (testbar)."""

    async def async_read_tree(self, branch: str | None = None) -> RemoteTree: ...

    async def async_read_file(self, path: str, branch: str | None = None) -> bytes | None: ...

    async def async_commit(
        self,
        artifacts: Mapping[str, bytes],
        changes: list[FileChange],
        *,
        head_sha: str,
        tree_sha: str,
        message: str,
        branch: str | None = None,
    ) -> str: ...

    async def async_close(self) -> None: ...


class GitHubClient:
    """Minimaler GitHub-REST-Client für die Git Data API."""

    def __init__(
        self,
        settings: SyncSettings,
        *,
        session: aiohttp.ClientSession | None = None,
        timeout: int = GITHUB_TIMEOUT,
        api_url: str = GITHUB_API_URL,
        retry_delays: Sequence[float] = RETRY_BACKOFF,
    ) -> None:
        self._settings = settings
        self._session = session
        self._owns_session = session is None
        self._timeout = timeout
        self._api_url = api_url.rstrip("/")
        # Tests setzen hier Nullverzögerungen: nie im Test schlafen.
        self._retry_delays = tuple(retry_delays)
        # Gemeinsame Rate-Limit-Sperre für alle Requests dieses Clients.
        self._rate_limit_gate = _RateLimitGate()

    # ------------------------------------------------------------------ HTTP
    def _url(self, path: str) -> str:
        return f"{self._api_url}/repos/{self._settings.repository}/{path.lstrip('/')}"

    def _request_path(self, url: str) -> str:
        """Pfad ohne Query für Logs: Query-Parameter gehören nicht ins Log."""

        prefix = f"{self._api_url}/repos/{self._settings.repository}/"
        return url.removeprefix(prefix).split("?", 1)[0]

    def _log_transport_failure(self, method: str, path: str, err: BaseException) -> None:
        _LOGGER.warning(
            "GitHub %s %s → %s (%s)",
            method,
            path,
            type(err).__name__,
            _one_line(err),
        )

    def _client_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self._session

    def _headers(self) -> dict[str, str]:
        # Der Token wird ausschließlich im Header verwendet: nie loggen, nie zurückgeben.
        return {
            "Authorization": f"Bearer {self._settings.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def _async_retrying(
        self,
        operation: Callable[[], Awaitable[_T]],
        *,
        method: str,
        path: str,
        attempts: int,
    ) -> _T:
        """Bis zu ``attempts`` Versuche bei vorübergehenden GitHub-Fehlern."""

        last: _TransientGitHubError | None = None
        for attempt in range(1, attempts + 1):
            try:
                # Vor jedem Request-Versuch (JSON und Bytes) auf die gemeinsame
                # Rate-Limit-Sperre warten – das gilt für alle Tasks des Clients.
                await self._rate_limit_gate.wait()
                return await operation()
            except _TransientGitHubError as failure:
                last = failure
                if failure.retry_after is not None:
                    # Rate-Limit: Sperrzeit global setzen; das Warten auf das
                    # Ende der Sperre übernimmt das Gate vor dem nächsten
                    # Versuch (kein doppeltes Sleep im Retry-Loop). Die
                    # Server-Wartezeit wird vollständig beachtet und nie
                    # gekappt; RETRY_ATTEMPTS und das Gesamt-Timeout
                    # begrenzen insgesamt.
                    self._rate_limit_gate.block(failure.retry_after)
                    _LOGGER.warning(
                        "GitHub %s %s → Rate-Limit erreicht, Request-Versuche "
                        "gesperrt für %.1f s (Versuch %s/%s)",
                        method,
                        path,
                        failure.retry_after,
                        attempt,
                        attempts,
                    )
                    if attempt >= attempts:
                        break
                    continue
                if attempt >= attempts:
                    break
                delay = self._retry_delay(attempt)
                _LOGGER.debug(
                    "GitHub %s %s vorübergehend fehlgeschlagen (Versuch %s/%s), "
                    "neuer Versuch in %.1f s",
                    method,
                    path,
                    attempt,
                    attempts,
                    delay,
                )
                await asyncio.sleep(delay)
        assert last is not None
        raise last.error from last

    def _retry_delay(self, attempt: int) -> float:
        """Backoff vor dem nächsten Versuch bei Nicht-Rate-Limit-Fehlern.

        Rate-Limit-Wartezeiten laufen stattdessen über das gemeinsame Gate
        (:meth:`_RateLimitGate.wait`) und werden nicht hier gesleeped.
        """

        if self._retry_delays:
            return self._retry_delays[min(attempt - 1, len(self._retry_delays) - 1)]
        return 0.0

    async def _async_json(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        retry: bool = True,
    ) -> Any:
        path = self._request_path(url)
        return await self._async_retrying(
            lambda: self._async_json_once(method, url, payload=payload, path=path),
            method=method,
            path=path,
            attempts=RETRY_ATTEMPTS if retry else 1,
        )

    async def _async_json_once(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None,
        path: str,
    ) -> Any:
        session = self._client_session()
        try:
            async with session.request(
                method,
                url,
                json=payload,
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as response:
                # Body immer lesen: ``response.content_length`` ist bei chunked
                # Antworten (``Transfer-Encoding: chunked``) ``None`` und taugt
                # nicht als Leer-Kriterium. GitHub antwortet regelmäßig so.
                raw = await response.read()
                if response.status >= 400:
                    self._raise_for_response(method, path, response.status, raw, response.headers)
                if response.status in NO_BODY_STATUSES or not raw:
                    return None
                try:
                    return json.loads(raw)
                except ValueError as err:
                    raise _error(
                        "github_unavailable",
                        "GitHub hat keine gültige Antwort geliefert (vermutlich eine "
                        "Störungsseite). Bitte später erneut versuchen.",
                    ) from err
        except (TimeoutError, aiohttp.ClientError) as err:
            self._log_transport_failure(method, path, err)
            raise _TransientGitHubError(
                _error(
                    "github_unavailable",
                    "GitHub ist momentan nicht erreichbar. Bitte später erneut versuchen.",
                )
            ) from err

    async def _async_bytes(self, url: str) -> bytes | None:
        path = self._request_path(url)
        return await self._async_retrying(
            lambda: self._async_bytes_once(url, path),
            method="GET",
            path=path,
            attempts=RETRY_ATTEMPTS,
        )

    async def _async_bytes_once(self, url: str, path: str) -> bytes | None:
        session = self._client_session()
        try:
            headers = {**self._headers(), "Accept": "application/vnd.github.raw+json"}
            async with session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=self._timeout)
            ) as response:
                if response.status == 404:
                    return None
                raw = await response.read()
                if response.status >= 400:
                    self._raise_for_response("GET", path, response.status, raw, response.headers)
                return raw
        except (TimeoutError, aiohttp.ClientError) as err:
            self._log_transport_failure("GET", path, err)
            raise _TransientGitHubError(
                _error(
                    "github_unavailable",
                    "GitHub ist momentan nicht erreichbar. Bitte später erneut versuchen.",
                )
            ) from err

    def _raise_for_response(
        self,
        method: str,
        path: str,
        status: int,
        raw: bytes,
        headers: Mapping[str, str] | None,
    ) -> None:
        """Einheitliche Fehlerbehandlung für JSON- und Byte-Pfade.

        Rate-Limits werden als vorübergehender Fehler mit Server-Wartezeit
        weitergereicht; andere vorübergehende Status nutzen den Standard-Retry.
        """

        try:
            self._raise_for_status(method, path, status, _decoded_or_empty(raw), headers)
        except SyncError as err:
            if err.code == "github_rate_limited":
                raise _TransientGitHubError(
                    err, retry_after=self._rate_limit_delay(headers)
                ) from err
            if status in RETRY_STATUSES:
                raise _TransientGitHubError(err) from err
            raise

    def _rate_limit_delay(self, headers: Mapping[str, str] | None) -> float:
        """Wartezeit aus ``Retry-After``/``X-RateLimit-Reset``, sonst Fallback."""

        if headers:
            retry_after = headers.get("Retry-After")
            if retry_after:
                try:
                    return max(float(retry_after), 0.0)
                except ValueError:
                    pass
            reset = headers.get("X-RateLimit-Reset")
            if reset:
                try:
                    return max(float(reset) - time.time(), 0.0)
                except ValueError:
                    pass
        return RATE_LIMIT_FALLBACK_DELAY

    def _raise_for_status(
        self,
        method: str,
        path: str,
        status: int,
        body: Any,
        headers: Mapping[str, str] | None,
    ) -> None:
        if status < 400:
            return
        message = ""
        if isinstance(body, dict):
            message = _one_line(body.get("message", ""))
        # Nur Methode, Pfad, Status und GitHubs Meldung: nie Token oder Payload.
        _LOGGER.warning("GitHub %s %s → HTTP %s (%s)", method, path, status, message)
        if status == 429 or (status == 403 and _is_rate_limit_response(body, headers)):
            # Vor dem Auth-Zweig prüfen: ein Rate-Limit ist kein Rechteproblem.
            raise _error("github_rate_limited", RATE_LIMIT_MESSAGE)
        if status in (401, 403):
            raise _error(
                "github_unauthorized",
                "Der GitHub-Token wurde abgelehnt oder hat keine Schreibrechte für "
                f"„{self._settings.repository}“.",
            )
        if status == 404:
            raise _error("github_not_found", self._not_found_message(path))
        if status in (409, 422):
            raise _error(
                "github_conflict",
                "Der Branch wurde während der Veröffentlichung geändert. "
                "Bitte den Vorgang erneut starten.",
            )
        if status >= 500:
            detail = f"HTTP {status}: {message}" if message else f"HTTP {status}"
            raise _error(
                "github_unavailable",
                f"GitHub ist momentan nicht erreichbar ({detail}). Bitte später erneut versuchen.",
            )
        raise _error("github_failed", f"GitHub hat die Anfrage abgelehnt (HTTP {status}).")

    def _not_found_message(self, path: str) -> str:
        """404 einordnen: Git-Ref oder generisch."""

        normalised = _with_leading_slash(path)
        if any(marker in normalised for marker in _REF_PATH_MARKERS):
            return _ref_not_found_message(
                self._settings.repository, _branch_from_ref_path(normalised)
            )
        return (
            f"Repository „{self._settings.repository}“ oder Branch nicht gefunden. "
            "Bitte Repository und Token prüfen."
        )

    # ------------------------------------------------------------------ Lesen
    async def async_read_tree(self, branch: str | None = None) -> RemoteTree:
        # Ohne expliziten Branch wird der erste konfigurierte Zielbranch verwendet.
        branch = quote(branch or self._settings.default_branch, safe="")
        ref = _as_mapping(
            await self._async_json("GET", self._url(f"git/ref/heads/{branch}")),
            "GitHub hat den Branch-Status nicht im erwarteten Format geliefert. "
            "Bitte später erneut versuchen.",
        )
        head_sha = str((ref.get("object") or {}).get("sha", ""))
        if not head_sha:
            raise _error("github_failed", "Der Branch hat keinen lesbaren Kopf-Commit.")
        commit = _as_mapping(
            await self._async_json("GET", self._url(f"git/commits/{head_sha}")),
            "GitHub hat den Commit nicht im erwarteten Format geliefert. "
            "Bitte später erneut versuchen.",
        )
        tree_sha = str((commit.get("tree") or {}).get("sha", ""))
        if not tree_sha:
            raise _error("github_failed", "Der Branch hat keinen lesbaren Baum.")
        tree = _as_mapping(
            await self._async_json("GET", self._url(f"git/trees/{tree_sha}?recursive=1")),
            "GitHub hat den Dateibaum nicht im erwarteten Format geliefert. "
            "Bitte später erneut versuchen.",
        )
        blobs: dict[str, str] = {}
        for entry in tree.get("tree") or []:
            if isinstance(entry, dict) and entry.get("type") == "blob":
                blobs[str(entry.get("path", ""))] = str(entry.get("sha", ""))
        return RemoteTree(
            head_sha=head_sha,
            tree_sha=tree_sha,
            blobs=blobs,
            truncated=bool(tree.get("truncated", False)),
        )

    async def async_read_file(self, path: str, branch: str | None = None) -> bytes | None:
        ref = quote(branch or self._settings.default_branch, safe="")
        return await self._async_bytes(self._url(f"contents/{path}?ref={ref}"))

    # ------------------------------------------------------------------ Schreiben
    async def _async_upload_blobs(
        self, uploads: Sequence[tuple[dict[str, Any], FileChange, bytes]]
    ) -> None:
        """Lädt die Blobs mit begrenzter Parallelität und Startintervall hoch.

        Jeder Upload trägt seinen SHA in den vorbereiteten Tree-Eintrag ein;
        die Reihenfolge der ``tree_entries`` bleibt dadurch exakt die
        changes-Reihenfolge, unabhängig von der Antwortreihenfolge. Höchstens
        :data:`BLOB_UPLOAD_CONCURRENCY` Uploads laufen gleichzeitig, ihre Starts
        sind zusätzlich global um :data:`BLOB_UPLOAD_MIN_START_INTERVAL`
        auseinandergezogen. Bei einem Fehler (oder Abbruch) werden alle
        Upload-Tasks abgebrochen und abgewartet, damit nichts im Hintergrund
        weiterläuft. Die Retry-Regeln pro Request bleiben über
        :meth:`_async_json` erhalten.
        """

        semaphore = asyncio.Semaphore(BLOB_UPLOAD_CONCURRENCY)
        # Globales Startintervall: Die Starts aller Uploads werden über ein
        # Lock serialisiert und mindestens BLOB_UPLOAD_MIN_START_INTERVAL
        # auseinandergezogen, um den Anfrage-Druck auf GitHub zu drosseln.
        pace_lock = asyncio.Lock()
        next_start = time.monotonic()

        async def _upload(entry: dict[str, Any], change: FileChange, data: bytes) -> None:
            nonlocal next_start
            async with semaphore:
                async with pace_lock:
                    delay = next_start - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    next_start = time.monotonic() + BLOB_UPLOAD_MIN_START_INTERVAL
                path = change.path
                started = time.monotonic()
                _LOGGER.debug("Blob-Upload gestartet: %s (%s Bytes)", path, len(data))
                try:
                    blob = _as_mapping(
                        await self._async_json(
                            "POST",
                            self._url("git/blobs"),
                            payload=await _blob_payload(data),
                        ),
                        "GitHub hat den Blob nicht im erwarteten Format geliefert. "
                        "Bitte den Vorgang erneut starten.",
                    )
                    entry["sha"] = str(blob.get("sha", ""))
                finally:
                    _LOGGER.debug(
                        "Blob-Upload beendet: %s (%.1f s)", path, time.monotonic() - started
                    )

        tasks = [
            asyncio.create_task(_upload(entry, change, data)) for entry, change, data in uploads
        ]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            # Kein Upload darf nach einem Fehler im Hintergrund weiterlaufen.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def async_commit(
        self,
        artifacts: Mapping[str, bytes],
        changes: list[FileChange],
        *,
        head_sha: str,
        tree_sha: str,
        message: str,
        branch: str | None = None,
    ) -> str:
        target_branch = branch or self._settings.default_branch
        started = time.monotonic()
        # Tree-Einträge in exakter changes-Reihenfolge: Entfernungen stehen
        # sofort fest, Uploads tragen ihren SHA in den vorbereiteten Eintrag
        # ein, Unverändertes erscheint wie bisher gar nicht im Tree.
        tree_entries: list[dict[str, Any]] = []
        uploads: list[tuple[dict[str, Any], FileChange, bytes]] = []
        for change in changes:
            if change.status == STATUS_REMOVED:
                tree_entries.append(
                    {"path": change.path, "mode": "100644", "type": "blob", "sha": None}
                )
                continue
            if change.status == STATUS_UNCHANGED:
                continue
            data = artifacts.get(change.path)
            if data is None:
                raise _error(
                    "publish_artifacts_unavailable",
                    f"Die Datei „{change.path}“ fehlt im Veröffentlichungssatz. "
                    "Bitte den Vorgang erneut starten.",
                )
            entry: dict[str, Any] = {
                "path": change.path,
                "mode": "100644",
                "type": "blob",
                "sha": "",
            }
            tree_entries.append(entry)
            uploads.append((entry, change, data))

        upload_bytes = sum(len(data) for _, _, data in uploads)
        removals = sum(1 for change in changes if change.status == STATUS_REMOVED)
        _LOGGER.info(
            "Commit auf %s begonnen: %s Blob-Uploads (%s Bytes), %s Entfernungen",
            target_branch,
            len(uploads),
            upload_bytes,
            removals,
        )
        await self._async_upload_blobs(uploads)
        uploads_finished = time.monotonic()
        tree = _as_mapping(
            await self._async_json(
                "POST",
                self._url("git/trees"),
                # base_tree hält alle nicht genannten Dateien unverändert.
                payload={"base_tree": tree_sha, "tree": tree_entries},
            ),
            "GitHub hat den Baum nicht im erwarteten Format geliefert. "
            "Bitte den Vorgang erneut starten.",
        )
        tree_finished = time.monotonic()
        new_tree_sha = str(tree.get("sha", ""))
        commit = _as_mapping(
            await self._async_json(
                "POST",
                self._url("git/commits"),
                payload={"message": message, "tree": new_tree_sha, "parents": [head_sha]},
            ),
            "GitHub hat den Commit nicht im erwarteten Format geliefert. "
            "Bitte den Vorgang erneut starten.",
        )
        commit_finished = time.monotonic()
        commit_sha = str(commit.get("sha", ""))
        quoted_branch = quote(target_branch, safe="")
        # Der Ref-Update ist der einzige Schritt, der nicht wiederholt werden darf:
        # ein Retry nach einem verlorenen 2xx könnte den Branch erneut verschieben
        # und den soeben erzeugten Commit verwaisen lassen. Retries für Blob, Baum
        # und Commit sind unkritisch (schlimmstenfalls verwaiste Objekte).
        await self._async_json(
            "PATCH",
            self._url(f"git/refs/heads/{quoted_branch}"),
            payload={"sha": commit_sha, "force": False},
            retry=False,
        )
        _LOGGER.info(
            "Commit auf %s abgeschlossen (%s): Uploads %.1f s, Baum %.1f s, "
            "Commit %.1f s, Ref %.1f s, gesamt %.1f s",
            target_branch,
            commit_sha[:7],
            uploads_finished - started,
            tree_finished - uploads_finished,
            commit_finished - tree_finished,
            time.monotonic() - commit_finished,
            time.monotonic() - started,
        )
        return commit_sha

    async def async_close(self) -> None:
        if self._session is None or not self._owns_session:
            return
        session = self._session
        self._session = None
        await session.close()


# --------------------------------------------------------------------------- Service


class PublishService:
    """Baut den Veröffentlichungsplan und führt ihn (außer im Dry-Run) aus."""

    def __init__(
        self,
        facade: Any,
        settings: SyncSettings,
        *,
        client_factory: Callable[[SyncSettings], GitHubClientProtocol] | None = None,
    ) -> None:
        self._facade = facade
        self._settings = settings
        self._client_factory = client_factory

    def _client(self, settings: SyncSettings) -> GitHubClientProtocol:
        if self._client_factory is not None:
            return self._client_factory(settings)
        return GitHubClient(settings)

    async def async_publish(
        self,
        target: str,
        *,
        dry_run: bool = False,
        message: str = "",
        user_id: str = "",
        allow_empty: bool = False,
        confirm_removals: bool = False,
    ) -> dict[str, Any]:
        """Veröffentlicht mit serverseitigem Gesamt-Timeout (Issue #289).

        Nach :data:`PUBLISH_TIMEOUT` Sekunden wird abgebrochen. Da zu diesem
        Zeitpunkt bereits ein Commit erfolgt sein kann, meldet der Fehler das
        ehrlich und verweist auf HA-Log und GitHub-Branch vor einem erneuten
        Versuch. Das ``finally`` mit :meth:`async_close` läuft dabei weiterhin
        zuverlässig im Inneren.
        """

        try:
            async with asyncio.timeout(PUBLISH_TIMEOUT):
                return await self._async_publish(
                    target,
                    dry_run=dry_run,
                    message=message,
                    user_id=user_id,
                    allow_empty=allow_empty,
                    confirm_removals=confirm_removals,
                )
        except TimeoutError:
            branch = self._safe_branch(target)
            minutes = round(PUBLISH_TIMEOUT / 60)
            _LOGGER.error(
                "Veröffentlichung nach %s nach %s Minuten abgebrochen (Timeout, dry_run=%s)",
                branch,
                minutes,
                dry_run,
            )
            if dry_run:
                message = (
                    f"Der Vergleich wurde nach {minutes} Minuten abgebrochen (Timeout). "
                    "Es wurden keine Daten geschrieben. Bitte später erneut versuchen."
                )
            else:
                message = (
                    f"Der Vorgang wurde nach {minutes} Minuten abgebrochen (Timeout). "
                    "Ein Commit kann bereits erfolgt sein – das ist nicht sicher "
                    "ausgeschlossen. Bitte vor einem erneuten Versuch das "
                    f"Home-Assistant-Log und den Branch „{branch}“ auf GitHub prüfen."
                )
            raise _error("publish_timeout", message) from None

    def _safe_branch(self, target: str) -> str:
        """Branch für Meldungen, auch wenn das Target ungültig ist."""

        try:
            return self._settings.target_for(target).branch
        except (SyncError, ValueError):
            return target or "(unbekannt)"

    async def _async_publish(
        self,
        target: str,
        *,
        dry_run: bool = False,
        message: str = "",
        user_id: str = "",
        allow_empty: bool = False,
        confirm_removals: bool = False,
    ) -> dict[str, Any]:
        settings = self._settings
        started = time.monotonic()
        if not settings.is_configured:
            raise _error(
                "publish_not_configured",
                "Die Veröffentlichung ist nicht konfiguriert. Bitte Repository und "
                "mindestens ein Publish-Ziel in den Einstellungen ergänzen.",
            )
        target_config = settings.target_for(target)
        settings.require_token()
        commit_message = normalise_message(message) or DEFAULT_COMMIT_MESSAGE
        _LOGGER.info(
            "Veröffentlichung gestartet: Ziel %s (Branch %s, dry_run=%s, Benutzer %s)",
            target,
            target_config.branch,
            dry_run,
            user_id or "-",
        )

        bundle = await self._facade.async_build_export(
            catalog_path=CATALOG_PATH, images_path=IMAGES_PATH
        )
        products = await self._facade.async_products()
        empty_catalog = bool(getattr(bundle, "empty_catalog", False))
        if empty_catalog and not dry_run and not allow_empty:
            _LOGGER.warning(
                "Veröffentlichen nach %s abgelehnt: lokaler Store ohne Produkte (Benutzer %s)",
                target,
                user_id or "-",
            )
            raise _error("publish_empty_catalog", EMPTY_CATALOG_MESSAGE)
        warnings: list[str] = []
        if empty_catalog:
            warnings.append(empty_catalog_warning(allow_empty=allow_empty, dry_run=dry_run))
        if empty_catalog and not dry_run:
            _LOGGER.warning(
                "Veröffentlichen nach %s mit leerem Katalog (allow_empty, Benutzer %s)",
                target,
                user_id or "-",
            )
        artifacts = build_artifacts(bundle, products)
        export_finished = time.monotonic()
        _LOGGER.info(
            "Export bereit: %s Produkte, %s Bilder, %s Bytes gesamt (%.1f s)",
            len(products),
            len(artifacts) - 1,
            sum(len(data) for data in artifacts.values()),
            export_finished - started,
        )

        client = self._client(settings)
        try:
            report_branch = target_config.branch
            commit_branch = target_config.branch
            tree_started = time.monotonic()
            report_tree = await client.async_read_tree(report_branch)
            tree_finished = time.monotonic()
            _require_complete_tree(report_tree)
            changes = diff_artifacts(artifacts, report_tree.blobs)
            diff_finished = time.monotonic()
            counts = _status_counts(changes)
            has_changes = _has_changes(counts)
            _LOGGER.info(
                "Vergleich mit %s: %s neu, %s geändert, %s entfernt, %s unverändert "
                "(Baum %.1f s, Diff %.1f s)",
                report_branch,
                counts[STATUS_ADDED],
                counts[STATUS_CHANGED],
                counts[STATUS_REMOVED],
                counts[STATUS_UNCHANGED],
                tree_finished - tree_started,
                diff_finished - tree_finished,
            )

            removed_images = sum(
                1
                for change in changes
                if change.kind == KIND_IMAGE and change.status == STATUS_REMOVED
            )
            existing_images = len(_managed_image_paths(report_tree.blobs))
            guard = publish_removal_guard(removed_images, existing_images)
            if guard:
                guard_message = removal_guard_message(removed_images, existing_images)
                if not dry_run and not confirm_removals:
                    _LOGGER.warning(
                        "Veröffentlichen nach %s abgelehnt: Löschschutz (%s Bilder, Benutzer %s)",
                        target,
                        removed_images,
                        user_id or "-",
                    )
                    raise _error("publish_removals_blocked", guard_message)
                warnings.append(guard_message)

            local_catalog = artifacts[CATALOG_PATH]
            catalog_change = next((item for item in changes if item.kind == KIND_CATALOG), None)
            if catalog_change is None or catalog_change.status == STATUS_UNCHANGED:
                product_counts = unchanged_product_counts(local_catalog)
            else:
                remote_catalog = await client.async_read_file(CATALOG_PATH, report_branch)
                product_counts = diff_products(local_catalog, remote_catalog)
            image_counts = diff_images(changes, len(artifacts) - 1)
            warning = " ".join(warnings) or None
            removal_guard = {
                "triggered": guard,
                "removed": removed_images,
                "existing": existing_images,
                "maxFiles": REMOVAL_GUARD_MAX_FILES,
                "share": REMOVAL_GUARD_SHARE,
                "confirmed": bool(guard and not dry_run and confirm_removals),
            }

            result = self._result(
                target=target,
                settings=settings,
                dry_run=dry_run,
                compare_branch=report_branch,
                commit_branch=commit_branch,
                changes=changes,
                counts=counts,
                product_counts=product_counts,
                image_counts=image_counts,
                warning=warning,
                removal_guard=removal_guard,
            )

            if dry_run:
                return result

            commit_sha: str | None = None
            if has_changes:
                commit_started = time.monotonic()
                commit_sha = await client.async_commit(
                    artifacts,
                    changes,
                    head_sha=report_tree.head_sha,
                    tree_sha=report_tree.tree_sha,
                    message=commit_message,
                    branch=commit_branch,
                )
                _LOGGER.info(
                    "Katalog nach %s veröffentlicht (%s Dateien, Commit %s, %.1f s, Benutzer %s)",
                    commit_branch,
                    len(changes),
                    commit_sha[:7],
                    time.monotonic() - commit_started,
                    user_id or "-",
                )

            result["deployment"]["triggered"] = commit_sha is not None
            result["commit"] = commit_sha
            result["changed"] = commit_sha is not None
            result["summary"] = _summary_with_warning(
                self._summary(
                    target,
                    settings,
                    counts,
                    product_counts,
                    image_counts,
                    dry_run=False,
                    committed=commit_sha is not None,
                    compare_branch=report_branch,
                ),
                warning,
            )
            return result
        finally:
            await client.async_close()

    def _result(
        self,
        *,
        target: str,
        settings: SyncSettings,
        dry_run: bool,
        compare_branch: str,
        commit_branch: str,
        changes: list[FileChange],
        counts: dict[str, int],
        product_counts: dict[str, int],
        image_counts: dict[str, int],
        warning: str | None = None,
        removal_guard: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        files = changes[:MAX_CHANGE_ENTRIES]
        deployment = {
            "triggered": False,
            "would_trigger": _has_changes(counts),
            "mode": "push",
            "workflow": "",
            "branch": commit_branch,
        }
        return {
            "target": target,
            "dry_run": dry_run,
            "repository": settings.repository,
            "branch": commit_branch,
            "compare_branch": compare_branch,
            "commit_branch": commit_branch,
            "commit": None,
            "changed": False,
            "counts": counts,
            "products": product_counts,
            "images": image_counts,
            "files": [change.to_dict() for change in files],
            "files_truncated": len(changes) > MAX_CHANGE_ENTRIES,
            "deployment": deployment,
            "removal_guard": removal_guard,
            "warning": warning,
            "summary": _summary_with_warning(
                self._summary(
                    target,
                    settings,
                    counts,
                    product_counts,
                    image_counts,
                    dry_run=dry_run,
                    committed=False,
                    compare_branch=compare_branch,
                ),
                warning,
            ),
        }

    @staticmethod
    def _summary(
        target: str,
        settings: SyncSettings,
        counts: dict[str, int],
        product_counts: dict[str, int],
        image_counts: dict[str, int],
        *,
        dry_run: bool,
        committed: bool,
        compare_branch: str,
    ) -> str:
        def _describe(values: dict[str, int], noun: str) -> str:
            return (
                f"{values['added']} {noun} neu, {values['changed']} geändert, "
                f"{values['removed']} entfernt, {values['unchanged']} unverändert"
            )

        files = (
            f"{counts['added']} Dateien neu, {counts['changed']} geändert, "
            f"{counts['removed']} entfernt, {counts['unchanged']} unverändert"
        )
        has_changes = _has_changes(counts)
        parts = [
            f"{_describe(product_counts, 'Produkte')} ({product_counts['total']} gesamt)",
            f"{_describe(image_counts, 'Bilder')} ({image_counts['total']} gesamt)",
            files,
        ]
        if dry_run:
            if has_changes:
                parts.append(
                    f"Vergleichsbasis: {compare_branch}. Dry-Run: Es wird nichts "
                    f"geschrieben. Beim Veröffentlichen würde ein Commit auf {compare_branch} "
                    "gepusht."
                )
            else:
                parts.append(
                    f"Vergleichsbasis: {compare_branch}. Dry-Run: Es wird nichts "
                    "geschrieben. Keine Änderungen: kein Commit und kein Deployment."
                )
            return "; ".join(parts) + "."
        if not has_changes:
            return (
                "; ".join(parts) + f". Vergleichsbasis: {compare_branch}. Keine Änderungen: nichts "
                "committet, kein Deployment ausgelöst."
            )
        if committed:
            return (
                "; ".join(parts)
                + f". Vergleichsbasis: {compare_branch}. Commit auf {compare_branch} "
                "gepusht; die im Repository konfigurierten Actions werden ausgelöst."
            )
        return "; ".join(parts) + ". Keine Änderungen: nichts committet, kein Deployment."


__all__ = [
    "BLOB_TO_THREAD_MIN_BYTES",
    "BLOB_UPLOAD_CONCURRENCY",
    "BLOB_UPLOAD_MIN_START_INTERVAL",
    "DEFAULT_COMMIT_MESSAGE",
    "EMPTY_CATALOG_MESSAGE",
    "FILE_STATUSES",
    "GitHubClient",
    "GitHubClientProtocol",
    "PUBLISH_TIMEOUT",
    "PublishService",
    "RATE_LIMIT_FALLBACK_DELAY",
    "REMOVAL_GUARD_MAX_FILES",
    "REMOVAL_GUARD_MIN_FILES",
    "REMOVAL_GUARD_SHARE",
    "RemoteTree",
    "blob_sha",
    "build_artifacts",
    "diff_artifacts",
    "diff_images",
    "diff_products",
    "empty_catalog_warning",
    "normalise_message",
    "ordered_images",
    "publish_removal_guard",
    "published_image_names",
    "removal_guard_message",
    "unchanged_product_counts",
]
