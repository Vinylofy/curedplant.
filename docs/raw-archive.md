# Bewaarbeleid voor ruwe winkeldata

De GitHub-workflow rolling-retention.yml verwerkt winkels om de beurt op Ubuntu.
De prijsreeks behoudt 34 dagen en de laatste prijs per product en winkel.
Bij gelijke tijdstempels bepaalt de hoogste UUID welke prijs blijft.
Voor Bol bewaart de cleanup de product-ID en EAN in retention_private.bol_product_eans in dezelfde transactie. De actuele importerstatus blijft intact.

| Soort waarneming | Minimumleeftijd voor verwijdering |
|---|---:|
| Bol met bronproduct, EAN en importhash | 48 uur |
| Overige succesvolle waarneming met zelfstandig EAN-bewijs | 72 uur |
| Herkende fout | 7 dagen |
| Ontbrekende EAN, open match, metadata-uitstel of onbekende status | Na 30 dagen beoordelen, geen automatische verwijdering |

De classificatie staat in scripts/workers/raw_retention.py. Expliciete fouten
gaan voor ontbrekende EAN's. Staging en de albumwachtrij houden gekoppelde
rijen vast. Een niet-Bol EAN blijft beschermd als geen bevestigd, gedateerd
bewijs bij dezelfde winkel en URL bestaat. Voor dagelijkse EAN-verrijking
moet ook de oorspronkelijke EAN van de worker gelijk zijn.

GitHub plant elke drie uur een ronde. De handmatige modus maintenance gebruikt dezelfde limieten bij een gemiste ronde. Per dataset verwerkt de taak maximaal 200 batches van 500 rijen per run.
De cursor per winkel in retention_private.sweep_cursor wordt in dezelfde
transactie bijgewerkt. Een nieuwe ronde controleert beschermde en vergrendelde
rijen opnieuw. De bewaartermijnen zijn ondergrenzen. Bij achterstand blijven
gegevens langer aanwezig. Iedere run meldt de aantallen bekeken, verwijderde
en nog te verwerken winkels of rijen. Een fout geeft een rode run.
Het log vermeldt per batch en winkel hoeveel beschermde raw records ouder dan 30 dagen zijn onder protected_over_30d.
Bij verouderde of mislukte WAL-archivering stopt de schrijftaak.

Zet de repositoryvariabele RETENTION_PAUSED op true om volgende runs te pauzeren.
Gebruik preview voor een steekproef zonder wijzigingen. Pilot verwijdert maximaal
60 keer 50 rijen per dataset. Verwijderde rijen zijn alleen via een bestaande
kopie of databaseback-up terug te halen.

## Handmatig E-archief

De Windows-workflow database-archive-e-pilot.yml heeft geen planning meer.
Bestaande archieven blijven staan. Gebruik voor controle de alleen-lezen opties.

Kies cleanup-plan met dataset raw_shop_scrapes voor een alleen-lezen controle
van maximaal tien wachtende bestanden. Restore-test leest twee checkpoints
terug in tijdelijke tabellen. De E:-schijf is de enige bekende archiefkopie.
Zeven dagen na afronding vervallen bestanden met de rolling-raw-v1-markering,
behalve het laatste herstelpunt per winkel. Oudere bestanden zonder markering
blijven buiten de automatische rotatie.

## Bol

Voer scripts/maintenance/sql/bol_state.sql eenmalig uit vóór ingebruikname op
een nieuwe database. De importer bewaart per winkel en bronproduct één EAN en
een inhoudshash in retention_private.bol_state. De eerste verwerking vergelijkt
met de laatste bestaande raw waarneming. De prijs, historie en compacte staat
worden in dezelfde transactie verwerkt. Een nieuwe meting zonder inhoudelijke
wijziging werkt de actualiteit bij en slaat geen volledig raw record op. De
getypeerde velden vervangen duplicaten in de nieuwe JSON. De importhash blijft
bij de waarneming. Bij terugdraaien van de importer de staat vóór heractivering
opnieuw valideren tegen de actuele feed.
