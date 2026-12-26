# Eindrapport Opdracht 02

## Resultaat

Opdracht 02 is lokaal geïmplementeerd als een lichte detectie- en
herstelvoorbereidingslaag bovenop Opdracht 01. De laag leest alleen compacte
health-artifacts en voert geen winkelscrape, databasequery, import, externe
notificatie of productie-uitrol uit.

## Afvinklijst

- [x] Trigger A voor strikt meer dan 500 unieke bruikbare records verlies.
- [x] Trigger B voor strikt meer dan 48 uur sinds de laatste gezonde volledige
  uitvoering.
- [x] Prijs en EAN blijven onafhankelijke vergelijkingssleutels.
- [x] Deelruns worden niet met volledige runs vergeleken.
- [x] Nul prijswijzigingen blijft toegestaan wanneer de dekking gezond is.
- [x] Exitcode 0 maskeert recordverlies niet.
- [x] Diagnose gebruikt bestaande tellers en optionele bestaande diagnostiek.
- [x] Geen nieuwe catalogusscan voor diagnose.
- [x] Eén idempotent incident per vergelijkingssleutel en trigger.
- [x] Herhaalde detecties worden samengevoegd.
- [x] Gezonde vergelijkbare herstelrun sluit het incident.
- [x] Hersteladvies blijft lokaal voorbereid en wordt niet automatisch uitgerold.
- [x] De bestaande tweemaal-daagse watchdog voert de controle uit.
- [x] Dry-run schrijft niets naar Supabase.

## Tests

De recovery-testsuite bevat negen geslaagde synthetische tests.

| Scenario | Resultaat |
|---|---|
| 499 records verlies | Geslaagd, geen trigger |
| 501 records verlies | Geslaagd, onderzoek gestart |
| 47 uur sinds gezonde run | Geslaagd, geen tijdtrigger |
| 49 uur sinds gezonde run | Geslaagd, tijdtrigger gestart |
| Groene run met 600 records verlies | Geslaagd, incident blijft open |
| Geplande deelrun | Geslaagd, geen verkeerde vergelijking |
| Twee gelijktijdige detecties | Geslaagd, één incident |
| Gezonde herstelrun | Geslaagd, incident gesloten |
| Lokale dry-run | Geslaagd, geen databasepad |

De gecombineerde Opdracht 01- en Opdracht 02-monitoringsuite bevat 38 tests en
slaagde volledig. De volledige repositorysuite bevat 344 tests. Daarvan
slaagden 286, 28 werden overgeslagen, één bestaande JPC-test faalde en 29 tests
gaven bestaande Windows-/fixtureerrors. Die fouten zijn niet door de
recovery-module veroorzaakt en blijven apart gedocumenteerd in het Opdracht 01
rapport.

## Incidenten

In de lokale checkout waren geen echte productie-health-artifacts beschikbaar,
dus er zijn geen echte productie-incidenten geclaimd.

Een synthetische controle met 501 records verlies en een oude gezonde run
detecteerde twee trigger-events. Eén event was recordverlies en één event was
de 48-uursgrens. In de merge-test werd een herhaalde detectie samengevoegd tot
één open incident. Een daaropvolgende gezonde run sloot het incident.

## Diagnose en herstel

De onderzoekscode rapporteert per incident de winkel, functie, scope, laatste
gezonde run, normale teller, actuele teller, recordverlies en trigger. De
oorzaak wordt compact ingedeeld als netwerk/blokkade, technische uitvoering,
paginering/selector, prijsuitlezing, EAN-verwerking of import/scope.

Veilige herstelacties zijn alleen adviezen. Netwerkproblemen verwijzen naar een
bestaande begrensde retry. Selector- en EAN-problemen verwijzen naar een lokale
codecorrectie en synthetische test. Bronblokkades worden niet omzeild. Import
wordt alleen onderzocht met nadruk op idempotentie. Elke incidentuitvoer bevat
expliciet `safe_to_auto_recover: false`.

## Gewijzigde bestanden

- `scripts/monitoring/recovery_control.py`  triggers, onderzoek, incidentmerge
  en hersteladvies.
- `tests/test_scraper_recovery.py`  negen synthetische tests.
- `.github/workflows/scraper-health-watchdog.yml`  voert na de heartbeatcontrole
  ook recovery-detectie uit, uploadt het recoveryrapport en laat de workflow
  falen wanneer open incidenten bestaan.
- `docs/scraper-recovery-report.md`  dit rapport.

De bestaande scraperimplementaties zijn inhoudelijk niet gewijzigd. Bestaande
lokale wijzigingen in de checkout zijn behouden.

## Kosten en databasebelasting

- Extra productqueries  nul.
- Extra Supabase-writes  nul.
- Nieuwe catalogusscans  nul.
- Permanente processen  nul.
- Nieuwe dependencies  nul.
- Nieuwe betaalde diensten  nul.
- Extra opslag  één compact recoveryrapport in het bestaande watchdog-artifact,
  met dezelfde korte artifact-retentie.
- Periodieke runtime  één lichte controle per watchdoguitvoering, gebaseerd op
  compacte artifacts.

## Openstaande punten

- Een echte productie-run moet nog een health-artifact opleveren voordat een
  incident in GitHub Actions kan worden bevestigd.
- De eerste scheduled watchdog-run is nog niet waargenomen.
- Hersteladvies is voorbereid, maar een concrete codecorrectie vereist een
  echte diagnose en een veilige lokale reproduceerbare fixture.
- Er is geen externe notificatie toegevoegd.

## Eerstvolgende actie

Wacht op de eerstvolgende watchdog-uitvoering en controleer het geüploade
`recovery-report.json`. Dit is een read-only controle en vereist geen nieuwe
productiewijziging.

