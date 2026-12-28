"""Einstellungen der Erweiterung inklusive der frickeldave-spezifischen Vorgaben.

Repository, Publish-Ziele, Token und Importquellen liegen im Options Flow
dieser Integration – nicht mehr im Store der Basis. Der GitHub-Token ist
write-only: Er wird gespeichert, aber nie zurückgegeben, geloggt oder in einer
API-Antwort verwendet (:meth:`SyncSettings.public_dict` liefert nur
``token_set``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from .const import (
    DEFAULT_CATALOG_URL,
    DEFAULT_IMAGE_BASE_URL,
    DEFAULT_LEGACY_PUBLISH_BRANCH,
    DEFAULT_PUBLISH_REPOSITORY,
    DEFAULT_PUBLISH_TARGETS,
)
from .errors import SyncError

TOKEN_SAVED_PLACEHOLDER: Final = "********"
_BRANCH_RE: Final = re.compile(r"^[A-Za-z0-9._/-]+$")
_LABEL_MAX_LENGTH: Final = 40


def _text(values: Mapping[str, Any], key: str, default: str) -> str:
    """Wert als Zeichenkette; leere oder fehlende Werte fallen auf ``default``."""

    raw = values.get(key)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned:
            return cleaned
    return default


@dataclass(frozen=True, slots=True)
class PublishTarget:
    """Ein konfigurierter Zielbranch mit seiner Anzeige im Panel."""

    branch: str
    label: str

    def as_dict(self) -> dict[str, str]:
        return {
            "branch": self.branch,
            "label": self.label,
            "badge": self.label[:3],
        }


def parse_publish_targets(value: Any) -> tuple[PublishTarget, ...]:
    """Liest zeilenweise ``branch:anzeigename``-Einträge und validiert sie."""

    if not isinstance(value, str):
        raise ValueError("Publish-Ziele müssen eine Zeichenkette sein.")
    targets: list[PublishTarget] = []
    seen: set[str] = set()
    for raw_line in value.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        branch, separator, label = line.partition(":")
        branch = branch.strip()
        label = label.strip()
        if not separator or not branch or not label:
            raise ValueError("Jede Zeile muss die Form branch:anzeigename haben.")
        if not _BRANCH_RE.fullmatch(branch):
            raise ValueError(f"Ungültiger Branch: {branch!r}.")
        if len(label) > _LABEL_MAX_LENGTH or any(ord(char) < 32 for char in label):
            raise ValueError(f"Ungültiger Anzeigename für {branch!r}.")
        if branch in seen:
            raise ValueError(f"Doppelter Branch: {branch!r}.")
        seen.add(branch)
        targets.append(PublishTarget(branch=branch, label=label))
    if not targets:
        raise ValueError("Mindestens ein Publish-Ziel ist erforderlich.")
    return tuple(targets)


def format_publish_targets(targets: tuple[PublishTarget, ...]) -> str:
    """Serialisiert validierte Ziele zurück in das Options-Format."""

    return "\n".join(f"{target.branch}:{target.label}" for target in targets)


@dataclass(frozen=True, slots=True)
class SyncSettings:
    """Ziel-Repository, Zugangsdaten und Importquellen."""

    repository: str = DEFAULT_PUBLISH_REPOSITORY
    publish_targets: str = DEFAULT_PUBLISH_TARGETS
    token: str = ""
    catalog_url: str = DEFAULT_CATALOG_URL
    image_base_url: str = DEFAULT_IMAGE_BASE_URL

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> SyncSettings:
        """Einstellungen aus ``data``/``options`` eines Config Entry lesen."""

        token = values.get("token")
        legacy_targets = f"{_text(values, 'prod_branch', DEFAULT_LEGACY_PUBLISH_BRANCH)}:Produktion"
        return cls(
            repository=_text(values, "repository", DEFAULT_PUBLISH_REPOSITORY),
            publish_targets=_text(values, "publish_targets", legacy_targets),
            token=token.strip() if isinstance(token, str) else "",
            catalog_url=_text(values, "catalog_url", DEFAULT_CATALOG_URL),
            image_base_url=_text(values, "image_base_url", DEFAULT_IMAGE_BASE_URL),
        )

    @classmethod
    def from_entry(cls, entry: Any) -> SyncSettings:
        """Einstellungen eines Config Entry (``options`` haben Vorrang)."""

        data = getattr(entry, "data", None) or {}
        options = getattr(entry, "options", None) or {}
        merged: dict[str, Any] = {**dict(data), **dict(options)}
        return cls.from_mapping(merged)

    def target_list(self) -> tuple[PublishTarget, ...]:
        return parse_publish_targets(self.publish_targets)

    def target_for(self, branch: str) -> PublishTarget:
        for target in self.target_list():
            if target.branch == branch:
                return target
        available = ", ".join(target.branch for target in self.target_list())
        raise SyncError(
            f"target muss einem konfigurierten Branch entsprechen (verfügbar: {available}).",
            code="validation_error",
        )

    @property
    def default_branch(self) -> str:
        return self.target_list()[0].branch

    @property
    def is_configured(self) -> bool:
        """Repository und mindestens ein gültiges Publish-Ziel sind Pflicht."""

        if not self.repository.strip():
            return False
        try:
            return bool(self.target_list())
        except ValueError:
            return False

    @property
    def token_set(self) -> bool:
        return bool(self.token)

    def require_token(self) -> None:
        """Ohne Token ist keine Veröffentlichung möglich (deutsche Meldung)."""

        if not self.token:
            raise SyncError(
                "Es ist kein GitHub-Token hinterlegt. Bitte unter Einstellungen → "
                "Frickeldave Store Sync ergänzen.",
                code="publish_token_missing",
            )

    def public_dict(self) -> dict[str, Any]:
        """Einstellungen ohne Geheimnis – Grundlage für Antworten und Logs."""

        return {
            "repository": self.repository,
            "publish_targets": self.publish_targets,
            "catalog_url": self.catalog_url,
            "image_base_url": self.image_base_url,
            "token_set": self.token_set,
        }
