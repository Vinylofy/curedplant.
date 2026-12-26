# Eindrapport lean scraperbewaking

Datum van deze lokale controle 26 december 2026. De controle is uitgevoerd op
branch `codex/bol-cover-fallback` in de lokale checkout van `Vinylofy/curedplant.`.
Er is geen productieplanning geactiveerd, geen winkel opnieuw benaderd en geen
Supabase-verbinding gebruikt.

## A. Wat bestond al

Cured Plant had al afzonderlijke prijs- en EAN-uitvoeringen met veel losse
samenvattingen.

- `scripts/workers/run_catalog_price.py` en de herbruikbare workflow
  `.github/workflows/_catalog-price-worker.yml` voeren prijsprocessen uit.
- `scripts/workers/run_daily_ean.py`, `run_ean_detail.py`, `ean_progress.py`
  en `.github/workflows/_daily-ean-worker.yml` ondersteunen EAN-details en
  dagelijkse cursors.
- `scripts/workers/jpc_run_diagnostics.py` publiceert voor JPC al veilige
  aantallen zoals pagina's, retries en statusvlaggen.
- Er zijn lokaal 70 workflowbestanden aangetroffen, waaronder 30 prijs- en 29
  EAN/detail-workflows met samen 59 cronregels.
- Er was geen uniforme functionele beoordeling met dezelfde statussen voor alle
  prijs- en EAN-scrapers. Er was ook geen gedeelde controle voor gemiste runs,
  laatste betrouwbare controle en heartbeatouderdom.

De checkout bevatte al andere ongetrackte lokale wijzigingen rond bol-cover,
Supabase en tests. Die zijn behouden en niet voor deze opdracht aangepast.

## B. Wat is aangepast

- [x] Prijsmonitoring in de nieuwe read-only health-module.
- [x] EAN-monitoring in dezelfde module met een eigen vergelijkingssleutel.
- [x] Historische referenties met medianen van maximaal tien gezonde runs.
- [x] Functionele beoordeling naast technische uitvoeringsstatus.
- [x] Detectie van gemiste runs op basis van compacte planningsregels.
- [x] Laatste betrouwbare prijs- en EAN-controle, waarbij deelruns niet meetellen.
- [x] Monitoringheartbeat en verouderingscontrole.
- [x] Watchdoglogica en een afzonderlijke artifact-watchdogworkflow. Deze draait
  twee keer per dag om 00:17 en 12:17 UTC.
- [x] Handmatig uitvoerbare veilige workflow voor een synthetische dry-run.
- [x] Lokale synthetische fixtures en geautomatiseerde tests.
- [x] Compact JSON-voorbeeldrapport.
- [x] Nederlandstalige technische documentatie en dit eindrapport.

Niet gerealiseerd is automatische aansluiting van iedere bestaande scraper op
één uniform run-exportformaat. De huidige scrapers leveren verschillende
samenvattingen. De module kan die samenvattingen adapteren wanneer de vereiste
velden aanwezig zijn, maar vult ontbrekende functionele tellers niet door een
productquery uit te voeren.

## C. Testresultaten

De nieuwe testsuite bevat 29 tests en slaagt volledig.

| Testgebied | Resultaat | Bewijs |
|---|---|---|
| Gezonde prijsrun zonder mutaties | Geslaagd | `tests/test_scraper_health.py` |
| Paginadaling van 40 naar 1 met exitcode 0 | Geslaagd | `test_page_drop_is_outage_even_with_exit_zero` |
| Productdaling | Geslaagd | `test_product_drop_is_outage` |
| EAN-daling | Geslaagd | `test_ean_drop_is_independent` |
| EAN-run zonder nieuwe identifiers | Geslaagd | `test_ean_without_new_identifiers_can_be_healthy` |
| Geplande deelrun | Geslaagd | `test_partial_run_uses_separate_scope_key` |
| Gemiste run en planning zonder uitvoeringsbewijs | Geslaagd | `test_missed_run_is_detected`, `test_schedule_without_execution_evidence_is_not_claimed_healthy` |
| Verouderde heartbeat | Geslaagd | `test_watchdog_stale` |
| Dubbele pagina's | Geslaagd | `test_duplicate_pages_are_visible` |
| Onvoldoende historie | Geslaagd | `test_no_history_is_explicit` |
| Bevestigde assortiments- of scopewijziging | Geslaagd | `test_confirmed_assortment_change_starts_a_new_baseline` |
| Bronconflict | Geslaagd | `test_source_conflict_is_not_healthy` |
| Dubbele runregistratie | Geslaagd | `test_duplicate_run_ids_count_once` |
| Verschillende frequenties voor prijs en EAN | Geslaagd | `test_staleness_is_function_specific` |
| Ontbrekende kritieke meetwaarden of technische status | Geslaagd | `test_missing_metrics_cannot_be_healthy`, `test_missing_technical_status_cannot_be_healthy` |
| Herhaalde slechte runs en baselinebescherming | Geslaagd | `test_bad_runs_do_not_become_baseline` |
| Onafhankelijke prijs- en EAN-status | Geslaagd | `test_price_and_ean_statuses_remain_independent` |
| Volledig lokale dry-run en geen productqueries | Geslaagd | `test_report_is_read_only_and_compact` |
| Privacy van log- en rapportuitvoer | Geslaagd | `test_sensitive_payloads_are_not_copied` |
| 1.000 compacte runs | Geslaagd | `test_thousand_compact_runs_do_not_require_catalog_data` |
| Worker-summaryadapter en artifact-watchdog | Geslaagd | `test_existing_worker_summaries_are_adapted_without_payloads`, `test_ean_worker_summary_remains_a_partial_scope`, `test_artifact_watchdog_uses_latest_compact_artifact` |
| Bootstrap zonder vooraf opgeslagen health-status | Geslaagd | `test_summary_history_bootstraps_without_prior_health_field` |
| Watchdog zonder artifacts faalt gesloten | Geslaagd | `test_artifact_watchdog_fails_closed_when_no_artifacts_exist` |

De fixture-CLI is ook uitgevoerd. De output bevat zes compacte assessments, de
status `gezond`, een actuele heartbeat en nul aanvullende productqueries of
writes. De vier relevante workflowbestanden zijn met PyYAML syntactisch
ingelezen.

Als gerichte regressiesmoke zijn daarnaast de bestaande suites
`test_jpc_run_diagnostics` en `test_worker_dispatch` uitgevoerd. Die vijf tests
slaagden.

De volledige bestaande repositorysuite is opnieuw geprobeerd nadat de
gedocumenteerde requirements waren geïnstalleerd. De suite bevatte 335 tests.
Er waren 277 geslaagde tests, 28 overgeslagen tests, één bestaande JPC-failure
en 29 errors. De errors kwamen uit Windows-specifieke `fcntl`-locking, een
encoding-probleem in bestaande bol-fixtures en bestaande checksumcontroles voor
Windows-baselines. De nieuwe monitoringtests en de gerichte bestaande
regressiesmoke slaagden volledig.

## D. Bewijs van geplande uitvoering

- Planning gevonden  ja. Er zijn 59 bestaande cronregels gevonden.
- Planning aantoonbaar actief  onbekend. GitHub Actions is lokaal niet als
  actieve service gecontroleerd.
- Scheduled run aantoonbaar uitgevoerd  onbekend. Er is geen live GitHub-run-ID
  als bewijs gebruikt.
- Monitoringrun aantoonbaar uitgevoerd  ja, lokaal. De CLI-fixture draaide op
  26 december 2026 met een vaste UTC-tijd.
- Watchdog operationeel  voorbereid en ingepland in GitHub Actions op 00:17 en
  12:17 UTC. Een eerste live scheduled run is nog niet waargenomen.

## E. Is de oplossing echt lean?

1. Extra databasequeries per monitoringrun  nul. De module heeft geen databaseclient.
2. Extra databasewrites  nul.
3. Producttabellen opnieuw gescand  nee.
4. Bestaande runstatistieken hergebruikt  ja, via compacte JSON-samenvattingen.
5. Extra opslag  één compact JSON-artifact wanneer de handmatige workflow wordt
   uitgevoerd. De workflow bewaart dit één dag. De module zelf schrijft geen
   permanente historie.
6. Extra GitHub Actions-runtime  lokaal gemeten als circa 0,3 seconde voor 29
   tests, inclusief de 1.000-run schaalproef. Dit is geen productiebenchmark.
7. Nieuwe permanente processen  nee.
8. Nieuwe betaalde diensten  nee.
9. Schaalbaarheid naar 1.000 winkels  de kernlogica is getest met 1.000
   compacte runs zonder catalogusdata. De belasting groeit met samenvattingen,
   niet met producten.
10. Eenvoudiger maken  de volgende vereenvoudiging is mogelijk door de module
    eerst alleen als lokale dry-run te gebruiken en pas later uniforme
    samenvattingsvelden aan bestaande workers toe te voegen.

De enige bewuste concessie is dat ontbrekende tellers als
`onvoldoende_historie` worden gemarkeerd. De bewaker verzint geen waarden en
voert geen extra productquery uit.

## F. Gewijzigde bestanden

- `scripts/monitoring/__init__.py`  markeert de nieuwe kleine monitoringmodule.
- `scripts/monitoring/scraper_health.py`  normaliseert run-samenvattingen,
  beoordeelt prijs en EAN afzonderlijk, berekent mediane referenties, detecteert
  gemiste runs, verouderde observaties, dubbele registraties, bronconflicten en
  heartbeatuitval.
- `scripts/monitoring/emit_run_summary.py`  hergebruikt de bestaande prijs- en
  EAN-summarybestanden zonder productpayloads te kopiëren.
- `scripts/monitoring/aggregate_health_artifacts.py`  bouwt een compacte
  watchdograpportage uit health-artifacts.
- `tests/test_scraper_health.py`  29 synthetische tests voor de kernscenario's.
- `tests/fixtures/scraper_health/runs.json`  lokale fixture zonder geheimen,
  productpayloads of databasegegevens.
- `.github/workflows/scraper-health-dry-run.yml`  handmatige workflow met
  read-only fixturecontrole en artifact-retentie van één dag.
- `.github/workflows/scraper-health-watchdog.yml`  afzonderlijke artifact-watchdog
  met alleen `actions: read`, handmatig en tweemaal daags ingepland.
- `.github/workflows/_catalog-price-worker.yml` en
  `.github/workflows/_daily-ean-worker.yml`  emitten na iedere run een compact
  health-artifact. Bestaande schedules zijn niet gewijzigd.
- `docs/scraper-health-monitoring.md`  gebruiks- en ontwerpdocumentatie.
- `docs/scraper-health-report.md`  dit eindrapport.

De bestaande actieve scraperworkflows zijn niet inhoudelijk gewijzigd. Alleen
de twee herbruikbare workflows maken aanvullend een klein read-only artifact.

## G. Kosten en risico's

Supabase krijgt geen extra verkeer omdat de module geen verbinding maakt. GitHub
Actions krijgt alleen overhead wanneer de handmatige dry-run wordt gestart. De
artifact-retentie is één dag. Er zijn geen nieuwe Python-dependencies en geen
structurele kosten.

Belangrijkste resterende risico's zijn het ontbreken van een uniform exportpunt
bij alle bestaande workers en het ontbreken van live bewijs dat elke cronplanning
daadwerkelijk loopt. De watchdog is als aparte GitHub Actions-workflow ingepland,
maar de eerste scheduled uitvoering is nog niet waargenomen. De gemiste-runfunctie gebruikt compacte planning plus
tolerantie, maar leest geen live GitHub-status en kent nog geen lijst voor
onderhoud, bewuste skips of tijdelijke blokkades. Een ongebruikelijk lange run
wordt alleen beoordeeld wanneer `runtime_seconds` in de samenvatting aanwezig is.
GTIN-validatie blijft bij de bestaande Vinylofy-regels en wordt niet opnieuw door
de monitor uitgevoerd. Een verborgen fout in een scraper die geen compacte
meetwaarden produceert blijft daarom `onvoldoende_historie` totdat de worker
een geschikt samenvattingsrecord levert.

## H. Openstaande punten

- Nog te implementeren  uniforme invulling van de minimale runvelden bij de
  bestaande prijs- en EAN-workers.
- Nog te testen  volledige bestaande repositorysuite na installatie van de
  al vereiste optionele modules.
- Nog te verifiëren  GitHub Actions scheduled runs, artifact-retentie en echte
  heartbeatlevering.
- Vereist productiegegevens  kalibratie van scope, planning en eventuele
  winkelspecifieke uitzonderingen.
- Vereist toestemming  iedere productie-integratie, schedule-wijziging,
  productiecredential of externe notificatie.

## I. Eerstvolgende actie

Laat lokaal één bestaande prijsworker en één bestaande EAN-worker hun reeds
beschikbare run-samenvatting naar het nieuwe compacte schema exporteren en voer
de dry-run opnieuw uit. Dit is veilig lokaal en vereist geen productieactivatie.

