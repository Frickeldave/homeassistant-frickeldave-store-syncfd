# Frickeldave Store Sync

Diese HACS-Integration ist die frickeldave-spezifische Erweiterung des
Frickeldave Stores. Sie veröffentlicht den Katalog auf frei konfigurierte Branches
und importiert Produkte samt Bildern von der Website. Sie arbeitet
ausschließlich über den Erweiterungspunkt der Basis-Integration
`frickeldave_store` und enthält selbst keine Store-Daten, keine Bilder und keine
Dateipfade der Basis.

## Funktionsumfang (0.2.0)

| Fähigkeit | Rolle | Was sie tut |
| --- | --- | --- |
| `publish` | `app_admin` | Baut den Website-Export über die Fassade, vergleicht ihn mit dem ausgewählten Branch und committet die Änderungen auf denselben Branch. Der Push löst die im Website-Repository konfigurierten Actions aus. Dry-Run liest nur. |
| `import` | `product` | Lädt den Website-Katalog und die Produktbilder, prüft Quellen gegen eine feste Allowlist und übergibt einen validierten Batch an die Basis. `overwrite` und Dry-Run wie bisher. Eigene Quellen nur `app_admin`. |

Beide Fähigkeiten registrieren sich beim Erweiterungspunkt der Basis
(Contract `2`) und werden über
`POST /api/frickeldave_store/features/{feature}` aufgerufen. Die Basis
authentifiziert, prüft `required_role` und routet; die fachliche Validierung
liegt hier.

**GitHub-Token:** Es wird ausschließlich im Options Flow dieser Integration
gespeichert und nur als `Authorization`-Header verwendet. Er wird nie
zurückgegeben, protokolliert oder exportiert; `token_set` ist das einzige
Kennzeichen nach außen. Ein leeres Token-Feld behält den gespeicherten Wert.

## Voraussetzung: Basis-Integration

Die Basis-Integration **`frickeldave_store`** ist Pflicht. Sie liefert Store,
Bilder, Rechte, Snapshots und die Fassade, gegen die diese Erweiterung arbeitet,
und muss zuerst installiert und eingerichtet sein:

- Repository: <https://github.com/Frickeldave/homeassistant-frickeldave-store>
- Benötigter Erweiterungspunkt: Contract `2` (Feld `dependencies` im Manifest)

HACS löst keine Abhängigkeiten zwischen Integrationen auf. Ist die Basis nicht
eingerichtet, bricht der Config Flow ab; ein Start ohne Basis scheitert bereits
an `dependencies`. Fehlt der Erweiterungspunkt oder spricht die Basis einen
anderen Vertrag, startet die Erweiterung nicht und meldet den Grund als
`ConfigEntryNotReady`:

> Die Basis spricht Vertrag 1, diese Erweiterung benötigt Vertrag 2. Bitte die
> Basis aktualisieren.

Die Reihenfolge lautet deshalb immer: Basis installieren, Basis einrichten,
danach diese Erweiterung installieren und einrichten.
`after_dependencies: ["http"]` sortiert nur die Einrichtung hinter den
HTTP-Baustein von Home Assistant und ersetzt die Basis nicht.

## Installation über HACS

1. HACS öffnen und dort **Benutzerdefinierte Repositories** (Custom
   Repositories) aufrufen.
2. Repository `Frickeldave/homeassistant-frickeldave-store-syncfd` eintragen und
   als Typ **Integration** wählen.
3. Die Integration `Frickeldave Store Sync` installieren.
4. Home Assistant neu starten.
5. Unter **Einstellungen → Geräte & Dienste → Integration hinzufügen** die
   Integration `Frickeldave Store Sync` einrichten.

## Konfiguration

Der Config Flow prüft nur, dass die Basis eingerichtet ist, und legt genau einen
Eintrag mit den frickeldave-Vorgaben an. Alle Einstellungen liegen im Options
Flow (Zahnrad am Integrationseintrag) und werden dort geprüft:

| Feld | Vorgabe | Bedeutung |
| --- | --- | --- |
| `repository` | `Frickeldave/frickeldave.github.io` | Ziel-Repository (`owner/name`). |
| `publish_targets` | `main:Produktion` | Ein Ziel pro Zeile im Format `branch:anzeigename`; Branch-Namen sind eindeutig, Anzeigenamen höchstens 40 Zeichen. |
| `token` | *(leer)* | Fine-grained Token, write-only. Leer lassen behält den gespeicherten Token. |
| `catalog_url` | `https://frickeldave.de/data/handmade.json` | Katalogquelle des Imports. |
| `image_base_url` | `https://raw.githubusercontent.com/Frickeldave/frickeldave.github.io/main/src/assets/handmade` | Bildbasis des Imports. |

Quellen-URLs müssen `https` auf Port 443 mit einem Host der Allowlist
(`frickeldave.de`, `raw.githubusercontent.com`) ohne Zugangsdaten sein. Abweichende
Werte werden mit einer deutschen Feldmeldung abgelehnt.

### Token-Berechtigungen

Der Token wird als **Fine-grained personal access token** nur für
`Frickeldave/frickeldave.github.io` angelegt:

- **Contents: Read and write** – Blobs, Bäume, Commits und der Branch-Ref.

Mehr Rechte braucht die Erweiterung nicht; insbesondere keine Actions-Berechtigung. Der alte Token aus der Basis wird
**nicht** übernommen: Nach dem Update auf die Erweiterung einen neuen Token
anlegen, hier eintragen und den alten widerrufen.

## Veröffentlichen: konfigurierte Branches

Das Optionsfeld `publish_targets` enthält ein Ziel pro Zeile:

```text
main:Produktion
preview:Preview
```

Der Branch vor dem Doppelpunkt ist der technische Zielname, der Text danach erscheint
am Button, im Dialog und im Toast. Vorgabe ist ausschließlich `main:Produktion`. Bei der
Migration wird `dev_branch` nicht als Publish-Ziel übernommen und `prod_workflow`
entfällt. Nur ein explizit bisheriger `prod_branch` wird als `<branch>:Produktion`
übernommen; mit den bisherigen Standardwerten ergibt das `main:Produktion`.

Für jedes Ziel gilt derselbe Ablauf:

1. Die Fassade baut Katalog und Bilder vollständig im Speicher.
2. Syncfd liest Baum und Katalog genau des ausgewählten Branch.
3. Der Bericht zeigt die Unterschiede gegenüber diesem Branch.
4. Bei einem echten Lauf committet Syncfd auf denselben Branch und aktualisiert dessen Ref.
5. Der Push löst die im Website-Repository konfigurierten Actions aus. Syncfd kennt weder
   Workflow-Namen noch `workflow_dispatch` und benötigt keine Actions-Tokenberechtigung.

| Einstellung | Vergleichsbasis | Commit auf | Deployment |
| --- | --- | --- | --- |
| `main:Produktion` | `main` | `main` | durch den Push auf `main` |
| `preview:Preview` | `preview` | `preview` | durch den Push auf `preview`, sofern dort Actions konfiguriert sind |

Gibt es gegenüber dem ausgewählten Branch keine Änderung, entstehen weder Commit noch
ein Deployment. Ein Dry-Run führt stets nur Lesezugriffe aus.

## Feature-Vertrag

Die Payloads sind identisch zu den bisherigen Endpunkten der Basis; das Panel
kann deshalb unverändert weiterarbeiten.

### `publish`

Anfrage:

```json
{"target": "main", "dry_run": false, "message": "", "allow_empty": false, "confirm_removals": false}
```

Antwort (`200`): `target`, `dry_run`, `repository`, `branch`, `compare_branch`,
`commit_branch`, `commit`, `changed`, `counts`
(`added`/`changed`/`removed`/`unchanged`/`total`), `products`, `images`, `files`,
`files_truncated`, `deployment`, `removal_guard`, `warning`, `summary`.

`target` muss exakt einem konfigurierten Branch entsprechen. `compare_branch` und
`commit_branch` sind daher identisch. `deployment.mode` ist `push`; ein Workflow-Name
wird nicht zurückgegeben. Ohne Änderungen entstehen weder Commit noch Deployment.
Details im Abschnitt
[Veröffentlichen: konfigurierte Branches](#veröffentlichen-konfigurierte-branches).

Der Löschschutz blockiert mehr als 10 entfernte Bilder oder mehr als ein Drittel
des Bildbestands; ein Dry-Run zeigt den Plan mit Warnung, ein echter Lauf
verlangt `confirm_removals`. Ein Store ohne veröffentlichbare Produkte wird nur
mit `allow_empty` geleert.

### `import`

Anfrage (alle Felder optional):

```json
{"source_url": "https://…", "image_base_url": "https://…", "import_images": true, "dry_run": false, "overwrite": false}
```

Antwort (`200`): `created`, `skipped`, `failed`, `images_imported`,
`products_total`, `errors` (`articleNumber`, `message`), `dry_run`,
`would_create`, `would_overwrite`, `overwritten`, `unchanged`, `summary`.

Ein Dry-Run lädt Katalog und Bilder, schreibt aber nichts: kein Batch, kein
Snapshot, keine Bilddatei. `overwrite` übernimmt ausschließlich die
Katalogfelder (`name`, `description`, `price`, `size`, `tags`, `visible`,
`customizable`, `stock`); Artikelnummer, Anlagedatum, Bilder, Buchungen und
Archiv-Status bleiben lokal.

### Fehlercodes

Antwortformat bei Fehlern: `{"error": {"code": "...", "message": "..."}}`.

| Code | Status | Bedeutung |
| --- | --- | --- |
| `validation_error` | 400 | Ungültige Felder, Werte oder URLs. |
| `forbidden` | 403 | Rolle fehlt (eigene Importquellen brauchen `app_admin`). |
| `publish_not_configured` | 400 | Repository oder mindestens ein gültiges Publish-Ziel fehlt. |
| `publish_token_missing` | 400 | Kein GitHub-Token hinterlegt. |
| `publish_empty_catalog` | 409 | Store ohne Produkte, `allow_empty` fehlt. |
| `publish_artifacts_unavailable` | 409 | Bild fehlt oder ist nicht lesbar. |
| `publish_removals_blocked` | 409 | Löschschutz ausgelöst, `confirm_removals` fehlt. |
| `github_unauthorized` | 502 | Token abgelehnt oder ohne Schreibrechte. |
| `github_not_found` | 404 | Repository oder Branch nicht gefunden. |
| `github_conflict` | 409 | Branch während der Veröffentlichung geändert. |
| `github_failed` | 502 | Unerwartete GitHub-Antwort. |
| `github_unavailable` | 502 | GitHub nicht erreichbar oder Störungsseite. |
| `catalog_unavailable` | 502 | Katalog nicht erreichbar. |
| `catalog_invalid` | 422 | Katalog ist kein gültiges JSON oder ohne `products`. |
| `feature_unavailable` | 409 | Fähigkeit installiert, aber nicht eingerichtet (z. B. Token fehlt). |
| `internal_error` | 500 | Unerwarteter Serverfehler (Traceback im HA-Protokoll). |

## Fassade und Grenzen

Die Erweiterung liest Produkte und Lagerstätten über `async_products` und
`async_locations`, baut den Export über `async_build_export` (Katalogbytes und
Bildartefakte im Speicher) und schreibt Importe ausschließlich über
`async_apply_import_batch`. Die stabilen Bildnamen (`<artikel>-NN.<endung>`)
entstehen hier aus den Bildmetadaten; die Dateien selbst liest und schreibt die
Basis.

Kein Zugriff auf `hass.data["frickeldave_store"]`, auf `store`, `models`,
`views`, `permissions` oder Dateipfade der Basis. Keine eigenen HTTP-Routen und
keine Persistenz von Store-Daten. Ein Snapshot entsteht beim Import implizit im
Batch (`pre-import-batch`); `async_create_snapshot` wird deshalb nicht zusätzlich
aufgerufen, und Veröffentlichen schreibt nie in den Store.

## Entwicklung

```bash
pip install ruff==0.17.3 mypy pytest==8.3.4 pytest-asyncio==0.24.0 \
  pytest-homeassistant-custom-component==0.13.205 homeassistant==2025.1.4 \
  aiohttp==3.11.11 voluptuous==0.15.2

ruff check .
ruff format --check .
mypy custom_components
pytest -q
```

Die CI führt zusätzlich `hassfest` und die HACS-Validierung
(`category: integration`) aus. Ein Node-Schritt existiert bewusst nicht: Die
Erweiterung bringt kein eigenes Frontend mit.

Die Tests nutzen einen Fake des Erweiterungspunkts (`tests/fake_base.py`) und
eine Fake-Fassade (`tests/fake_facade.py`), weil die Basis im CI dieser
Erweiterung nicht installiert ist.

## Mitwirken

Fehler und Wünsche bitte über den
[Issue-Tracker](https://github.com/Frickeldave/homeassistant-frickeldave-store-syncfd/issues)
melden. Fachlicher Kontext und Architektur stehen in
[Issue #289](https://github.com/Frickeldave/frickeldave.github.io/issues/289).

## Lizenz

[MIT](LICENSE)
