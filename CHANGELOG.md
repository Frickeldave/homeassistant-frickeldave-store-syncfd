# Changelog

Alle nennenswerten Änderungen dieser Integration. Das Format orientiert sich an
[Keep a Changelog](https://keepachangelog.com/de/1.1.0/); die Versionen folgen
[Semantic Versioning](https://semver.org/lang/de/).

## [Unreleased]

### Added

- **Frei konfigurierbare Publish-Ziele (0.2.0).** Das mehrzeilige Optionsfeld
  `publish_targets` verwendet das Format `branch:anzeigename`; Vorgabe ist
  `main:Produktion`. Syncfd meldet die Ziele über `panel_data.targets` nach Contract 2,
  sodass die Basis einen Button je konfiguriertem Branch rendert.

### Changed

- **Vergleich und Commit verwenden denselben ausgewählten Branch.** Ein echtes
  Veröffentlichen pusht direkt auf dieses Ziel; `deployment.mode` ist `push`.
  Der Erweiterungspunkt wird von Contract 1 auf 2 angehoben, die Integration auf 0.2.0.
  Bei der Migration wird kein `dev`-Ziel automatisch übernommen.

### Removed

- **Feste dev/prod-Ziele und Workflow-Dispatch.** `dev_branch`, `prod_branch` und
  `prod_workflow` sind keine Optionsfelder mehr. Syncfd kennt keine Workflow-Namen,
  ruft keine `dispatches`-Endpunkte auf und benötigt keine Actions-Tokenberechtigung.

### Fixed

- **GitHub-Rate-Limits werden erkannt und die Upload-Drosselung verschärft (0.2.2).**
  Ein echtes Publish mit 207 Uploads lief in 0.2.1 in ein sekundäres
  Rate-Limit (HTTP 403), das fälschlich als „Token abgelehnt“ erschien. Neu:
  HTTP 429 sowie 403 mit Rate-Limit-Hinweis (Text oder
  `X-RateLimit-Remaining: 0`) melden `github_rate_limited` (HTTP 429) mit
  ehrlicher Meldung (vorübergehendes Limit, kein Rechteproblem; nach
  ausgeschöpften Versuchen Wartezeit sowie Prüfung von HA-Log und
  GitHub-Branch). Ein gemeinsames Rate-Limit-Gate pro Client sperrt bei
  einem Limit alle Request-Versuche (JSON und Bytes, auch parallele
  Blob-Uploads), bis die Server-Wartezeit (`Retry-After`/
  `X-RateLimit-Reset`, vollständig und ohne Kappung, sonst konservativer
  Fallback) abgelaufen ist – innerhalb des 540-s-Gesamt-Timeouts, ohne
  Endlosschleife. Die Blob-Uploads sind auf maximal 2 parallele
  Requests mit globalem Mindest-Startintervall von 0,75 s gedrosselt.
- **Veröffentlichung großer Kataloge bricht nicht mehr am Timeout ab (#289).**
  Die Blob-Uploads eines Commits laufen jetzt mit höchstens vier parallelen
  Requests; die Reihenfolge der Tree-Einträge bleibt exakt die changes-Reihenfolge,
  und bei einem Fehler werden alle Upload-Tasks abgebrochen und abgewartet, sodass
  nichts im Hintergrund weiterläuft. Die Base64-Erzeugung großer Bildpayloads
  (ab 256 KiB) läuft über `asyncio.to_thread` außerhalb der Event-Loop. Ein
  serverseitiger Gesamt-Timeout von 540 Sekunden bricht die Veröffentlichung mit
  `publish_timeout` (HTTP 504) ab: der Dry-Run meldet ehrlich, dass keine Daten
  geschrieben wurden, der echte Publish warnt, dass ein Commit bereits erfolgt
  sein kann, und verweist vor einem erneuten Versuch auf HA-Log und GitHub-Branch.
  Neue Stufen-Logs (Export-Umfang, Vergleich, Commit-Beginn mit Upload-Anzahl und
  Bytes, Dauern je Stufe, Debug pro Blob) enthalten keine Token.
- **Prod-Dispatch ruft jetzt den richtigen GitHub-Endpoint auf (#289).**
  `GitHubClient.async_dispatch_workflow` postete auf
  `actions/workflows/<workflow>/run` — diesen Pfad kennt die GitHub-API nicht, sie
  antwortet dort mit 404. Der Dispatch geht jetzt an
  `POST actions/workflows/<workflow>/dispatches`, sodass „Nach Prod
  veröffentlichen“ `fd-deploy-prd.yml` wieder auslöst. Der 404-Fallback nennt
  weiterhin Workflow, Branch und den Hinweis auf „Actions: Read and write“.
- **Prod meldet und startet ohne Änderungen kein Deployment mehr (#289).**
  `deployment.would_trigger` richtet sich jetzt für beide Ziele ausschließlich nach
  den Dateiänderungen des Berichts; für `prod` ist es nicht länger fest auf `true`
  gesetzt. Ohne neue, geänderte oder entfernte Dateien wird
  `fd-deploy-prd.yml` auch beim echten Veröffentlichen nicht mehr ausgelöst, es
  entsteht kein Commit, und die Zusammenfassung nennt „Keine Änderungen: nichts
  committet, kein Deployment ausgelöst.“ Der Workflow läuft nur noch, wenn es
  tatsächlich etwas zu promoten gibt.
- **Ein 404 beim Prod-Workflow nennt jetzt Workflow, Branch und Token-Recht (#289).**
  Antwortet GitHub auf `POST actions/workflows/<workflow>/dispatches` mit 404, nennt die
  Meldung den konfigurierten Workflow und Produktionsbranch sowie die
  wahrscheinlichsten Ursachen (falscher Workflow-Name oder Branch, fehlendes
  Recht „Actions: Read and write“) — statt pauschal „Repository oder Branch nicht
  gefunden“. Ein 404 auf `git/ref(s)` nennt Repository, den Branch aus dem Pfad und
  das Recht „Contents: Read and write“; andere 404-Antworten behalten die
  bisherige Meldung.
- **Prod-Dry-Run vergleicht jetzt gegen `main` (#289).**
  Der Bericht für „Nach Prod veröffentlichen“ liest den Dateibaum und den
  Katalog des Produktionsbranchs (`main`) statt immer `dev`; Zähler, Produkte,
  Bilder, Dateiliste und Löschschutz spiegeln damit das, was nach der Promotion
  tatsächlich in Produktion ankommt. Der Commit bleibt auf `dev`, und
  `fd-deploy-prd.yml` wird unverändert auf `main` ausgelöst. Die Antwort enthält
  zusätzlich `compare_branch` (Vergleichsbasis des Berichts) und `commit_branch`
  (Zielbranch des Commits), und die Zusammenfassung nennt die Vergleichsbasis.
- **Der Dry-Run meldet Produkte nicht mehr fälschlich als neu (#289).**
  Ist `handmade.json` byte-identisch, gelten alle Produkte als unverändert und
  GitHub wird für den Katalogvergleich nicht mehr gelesen. Die Produktzähler
  passen damit zu den Dateizählern.
- **GitHub-Fehler beim Veröffentlichen sind jetzt diagnostizierbar (#289).**
  Antwortet GitHub mit 5xx, nennt die Meldung zusätzlich den HTTP-Status und
  GitHubs `message` (einzeilig, gekürzt, ohne Token oder Payload) — statt nur
  „Störung auf der GitHub-Seite“. Jede fehlgeschlagene Antwort wird mit Methode,
  Pfad (ohne Query), Status und Meldung als Warnung protokolliert. Vorübergehende
  Fehler (Timeout, `aiohttp.ClientError`, HTTP 500/502/503/504) werden bis zu drei
  Mal versucht (Backoff 0,5 s, dann 1,5 s); das abschließende
  `PATCH git/refs/heads/<branch>` bleibt bewusst ohne Retry, weil es nicht
  idempotent ist.

## [0.1.0] - 2026-11-02

Erste Version: Die frickeldave-spezifische Synchronisation lebt vollständig in
dieser Erweiterung. Sie registriert ihre Fähigkeiten beim Erweiterungspunkt der
Basis `frickeldave_store` (Contract 1) und arbeitet ausschließlich über deren
Fassade.

### Hinzugefügt

- Feature `publish` (Rolle `app_admin`): Veröffentlichen nach `dev` und `prod`
  wie bisher – `dev` ist der einzige Schreibpunkt, `prod` committet auf `dev` und
  dispatcht `fd-deploy-prd.yml`; Dry-Run ohne Schreibwirkung, Löschschutz
  (`confirm_removals`), `allow_empty`, stabile Bildnamen und strukturierte
  Fehlercodes.
- Feature `import` (Rolle `product`): Katalogimport inklusive Bilder mit
  Dry-Run, `overwrite`, Zählern und SSRF-Allowlist; eigene `source_url` und
  `image_base_url` nur für `app_admin`. Geschrieben wird ausschließlich über
  `async_apply_import_batch`.
- Options Flow mit Repository, Dev-/Prod-Branch, Prod-Workflow, write-only
  GitHub-Token und Importquellen; deutsche Feldmeldungen.
- Deutsche und englische Übersetzungen für Config- und Options-Flow.
- Tests mit Fake-Erweiterungspunkt und Fake-Fassade: Registrierung, Rollen,
  Payload-Vertrag, Dry-Run ohne Schreibwirkung, Löschschutz, Allowlist,
  Fehlercodes und der Nachweis, dass der Token nie in Antworten oder Logs
  erscheint.

### Geändert

- Die Erweiterung startet nicht mehr ohne Erweiterungspunkt: Fehlt die Basis oder
  passt die Vertragsversion nicht, meldet das Setup den Grund als
  `ConfigEntryNotReady` statt still ohne Features weiterzulaufen.
- Options-Änderungen laden den Eintrag neu, damit `ready` und `reason` der
  Fähigkeiten (z. B. fehlender Token) sofort stimmen.

### Entfernt

- Nichts. Die Basis `frickeldave_store` bleibt unverändert; ihr eingebauter
  Fallback für `publish` und `import` läuft weiter, bis er in einem eigenen
  Release entfernt wird.
