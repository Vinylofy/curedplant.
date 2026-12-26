# Lean scraper health monitoring

Deze module beoordeelt compacte run-samenvattingen die al door Cured Plant
worden gemaakt. De module heeft geen Supabase-client, leest geen producttabellen,
scrapet geen winkels opnieuw en schrijft geen productiegegevens.

## Gebruik

Voer lokaal een synthetische, read-only controle uit vanuit de repository-root:

```text
python -m scripts.monitoring.scraper_health \
  --input tests/fixtures/scraper_health/runs.json \
  --output output/scraper-health/report.json \
  --now 2026-12-26T00:00:00Z
```

De invoer mag een lijst met runs zijn of een object met `runs`, `schedules`,
`thresholds` en optioneel `last_heartbeat`. Een run gebruikt bij voorkeur de
velden `run_id`, `shop_id`, `scraper_id`, `function`, `run_type`, `scope_id`,
`started_at`, `ended_at`, `technical_status`, `exit_code` en een compact
`metrics`-object.

Prijs en EAN gebruiken afzonderlijke vergelijkingssleutels. De sleutel bevat
winkel, scraper, functie, runtype en scope. Een deelrun wordt daarom niet met
een volledige run vergeleken. Alleen gezonde vergelijkbare runs tellen mee voor
de mediaan, met een venster van maximaal tien runs en minimaal vijf voor een
relatieve beoordeling. Een run zonder voldoende historie krijgt
`onvoldoende_historie`. Een technische fout, ernstige daling, gemiste run of
verouderde heartbeat krijgt `storing`.

`price_changes_detected == 0` en `new_gtins == 0` zijn op zichzelf geen fout.
Een volledige controle wordt alleen als laatste betrouwbare observatie gebruikt
wanneer de run functioneel gezond is. Deelruns vernieuwen die datum niet.

De module retourneert alleen compacte tellers, ratios, redenen en timestamps.
Product-URLs, HTML, EAN-lijsten, foutteksten en credentials worden niet gekopieerd.

## Workflow

`.github/workflows/scraper-health-dry-run.yml` is uitsluitend `workflow_dispatch`.
Hij gebruikt de synthetische fixture en bewaart één klein artifact voor één dag.
Er wordt geen productieplanning toegevoegd of geactiveerd.

De bestaande herbruikbare prijs- en EAN-workflows maken na afloop van hun eigen
worker nu één compact health-artifact. `scraper-health-watchdog.yml` haalt deze
artifacts in een afzonderlijke read-only workflow op en controleert de nieuwste
heartbeat en compacte historie twee keer per dag om 00:17 en 12:17 UTC. De
workflow blijft ook handmatig startbaar.

## Bronnen en beperkingen

De bestaande repository bevat onder meer `scripts/workers/jpc_run_diagnostics.py`,
`run_catalog_price.py`, `run_daily_ean.py` en `ean_progress.py`. Deze leveren
bruikbare samenvattingen, maar geen uniforme health-status voor alle winkels.
De nieuwe module biedt die uniforme beoordeling als adapterlaag. Het vullen van
de compacte runvelden bij iedere bestaande scraper is nog niet automatisch
geregeld, omdat de huidige scrapers verschillende uitvoerformaten hebben.

De recoverylaag in `scripts/monitoring/recovery_control.py` gebruikt dezelfde
artifacts voor het recordverlies- en 48-uurscriterium. De volledige beschrijving
staat in `docs/scraper-recovery-report.md`. Een incident levert een diagnose en
een lokaal hersteladvies op. Automatische productieherstelacties zijn bewust
uitgeschakeld.

