# Automatisch herstel

De workflow scraper-auto-recovery controleert elk kwartier geplande runs op main.
De handmatige controle is standaard alleen-lezen. Met apply actief kan hij
uitsluitend de mislukte jobs van de nieuwste geplande run opnieuw starten.
GitHub gebruikt daarbij dezelfde commit en invoer, inclusief eventuele
productieschrijfacties. Na minimaal 15 minuten en maximaal 12 uur is één
herhaling toegestaan. Een nieuwere run, annulering of tweede poging stopt
herhaling. De volgende controle leest de werkelijke uitkomst terug uit GitHub.

De tabel in de Actions-samenvatting vermeldt de foutreeks binnen het venster
van vier dagen plus vandaag (UTC). Controleer bij investigate de gekoppelde
run en de mislukte stap. Bij missing of stale controleer je de planning.
De controle faalt bij blijvende uitval of als de aparte watchdog uitvalt.
GitHub Actions bepaalt via de persoonlijke meldingsinstellingen wie dat ziet.

De watchdog verwerkt geplande compacte rapporten van de laatste 14 dagen
en het laatste incidentrapport. De heartbeat mag maximaal 26 uur oud zijn.
Prijs en EAN worden afzonderlijk beoordeeld. De gedeelde Linux-catalogusworker
en Variaworld blokkeren een volledige geplande prijsimport bij meer dan
500 producten verlies tegenover de laatste succesvolle volledige meting.
Zonder eerste meting verschijnt een waarschuwing en gelden de bestaande
validaties. Bij een downloadfout stopt de import. Deelruns tellen niet mee.
Controleer bij een echte assortimentswijziging de bron voordat je ingrijpt.
Voor gespecialiseerde workers zonder compact rapport geldt alleen de technische
controle. Er worden geen scraperbronnen herschreven of controles uitgeschakeld.

## Codex-reparaties na de technische controle

De aparte Codex-taak controleert elk uur open incidenten met
`python -m scripts.monitoring.repair_queue` en de watchdograpporten.
De taak beoordeelt het risico, verzamelt bewijs en voert de tests uit.
De lokale helper release_gate controleert het rapport en de Git-wijziging.
De helper draait zelf geen tests en heeft geen eigen planning.

Maak een schone worktree op de actuele origin/main. Eén commit per incident
met één winkelspecifieke Python-bron en regressietests. Vergelijk een
alleen-lezen proef met dezelfde scope van een gezonde uitvoering.
Vereist zijn minimaal 95% dekking, maximaal 500 verloren records en geldige
prijzen of EAN's volgens de bestaande controles. Beoordeel ook onverwachte
stijgingen, duplicaten en veranderingen in betekenis. Geen automatische
uitrol bij onzekere verwerking of wijzigingen in schrijven, transacties,
schema, geldbedragen, EAN-koppelingen, rechten of gedeelde infrastructuur.

Bewaar bewijs en JSON buiten de worktree. Vul sha, shop, kind (price of ean),
incident, baseline_run, baseline, dry_count, test_log en dry_log in.
Bevestig uitsluitend na controle low_risk, reproduced, tests_passed,
read_only, quality_passed, same_scope, incident_current en no_active_run.
Gebruik vanuit de worktree het vertrouwde script uit de ongewijzigde basis
met argumenten check en vervolgens push, elk gevolgd door het JSON-pad.
Gebruik geen force push. Bij een gewijzigde main opnieuw beoordelen.

Controleer de eerste echte run op de nieuwe revisie. Bij een aangetoonde
regressie voeg production_sha, production_run en confirmed_regression toe
en gebruik revert met hetzelfde rapport. Dit maakt een tegencommit zolang
main op de reparatie staat. Er worden geen databasegegevens teruggedraaid.
Bij conflicten, onduidelijk bewijs of mogelijke gegevensschade direct melden.
