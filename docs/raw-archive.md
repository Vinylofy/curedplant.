# Bewaarbeleid voor ruwe winkeldata

De Windows-workflow database-archive-e-pilot.yml kopieert vanaf 48 uur na
scraped_at naar E:. Het exportmoment en de verwijdertermijn zijn afzonderlijk.
De prijsreeks behoudt de bestaande 34 dagen en bescherming van de laatste prijs.

| Soort waarneming | Minimumleeftijd voor verwijdering |
|---|---:|
| Bol met bronproduct, EAN en importhash | 48 uur |
| Overige succesvolle waarneming met zelfstandig EAN-bewijs | 72 uur |
| Herkende fout | 7 dagen |
| Ontbrekende EAN, open match, metadata-uitstel of onbekende status | 30 dagen |

De classificatie staat in scripts/workers/raw_retention.py. Expliciete fouten
gaan voor ontbrekende EAN's. Staging en de albumwachtrij houden gekoppelde
rijen vast. Een niet-Bol EAN blijft beschermd als geen bevestigd, gedateerd
bewijs bij dezelfde winkel en URL bestaat. Voor dagelijkse EAN-verrijking
moet ook de oorspronkelijke EAN van de worker gelijk zijn.

De geplande taak verwerkt maximaal 60 batches van 2.000 regels per run en
maximaal 60 cleanupbestanden. Iedere transactie verwijdert maximaal 500
raw records na SHA-256-controle van de export en vergelijking van alle velden
met de actuele rij. Bestanden met meerdere termijnen krijgen een deferred-bestand
voor de volgende termijn. Alleen een afgerond bestand krijgt een cleanupmarker.
Later vrijgegeven koppelingen en invoer achter een reeds gepasseerd
checkpoint vragen een aparte controle. Verplaats de cursor niet handmatig.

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
