# Ruwe scraperdata

De workflow database-archive-e-pilot.yml in curedplant. draait vier keer per dag
op de Windows-runner. De grens voor raw_shop_scrapes is zeven dagen.
De bestaande JSONL-bestanden op E:\Vinylofy\database-archive zijn de enige
bekende archiefkopie. Verlies van deze schijf kan dus onherstelbaar zijn.

Elke winkel heeft een eigen checkpoint op scraped_at en id. Een leesronde
stopt voor die winkel bij een onvolledige batch. Achteraf ingevoerde records
met een oudere sleutel vallen buiten die cursor. De historische som van alle
manifesten zegt daarom niets over de exacte resterende achterstand.

Voor controle gebruik je workflow_dispatch met dataset raw_shop_scrapes en
operation restore-test. Twee checkpointbestanden worden met SHA-256 gecontroleerd
en teruggelezen in tijdelijke PostgreSQL-tabellen. De controle vergelijkt
unieke IDs, aantallen en alle JSON-velden. De transactie wordt teruggedraaid.
Dit bewijst alleen de leesbaarheid van de geselecteerde bestanden.

De geplande cleanup vergelijkt per maximaal 500 rijen de volledige inhoud
met de kopie, inclusief tijdstip en payload. Records van maximaal zeven dagen,
stagingverwijzingen en dagelijkse EAN-bewijzen zonder bevestigde kopie blijven beschermd.
De prijsworker combineert de raw EAN met het eerder vastgelegde, gedateerde
EAN-bewijs uit shop_product_links. Bij verschillende geldige codes wordt
geen automatische match gekozen.
De planmodus gebruikt dezelfde selectie. Een gemarkeerd bestand wordt niet
automatisch opnieuw verwerkt als een koppeling later vervalt. Bij een afwijking
in het bestandsformaat of de controlesom stopt de verwerking. Onderzoek dan
het manifest en de schijf voordat je de workflow hervat. Verwijder geen
checkpointbestanden om een herstart te forceren.

De prijsretentie en de levensduur van bestaande bestanden op E: zijn ongewijzigd.


Per geplande run verwerkt de taak maximaal 60 nieuwe raw batches van 2.000
rijen en maximaal 60 cleanupbestanden. Daardoor loopt de achterstand geleidelijk
terug. De grens is een minimumleeftijd, geen garantie dat na zeven dagen elke
rij verdwenen is.

Na zeven dagen vanaf de cleanup vervallen nieuwe voltooide raw kopieën
met de markering rolling-raw-v1. Het actuele checkpoint per winkel blijft
bewaard voor herstel. Bestanden zonder die markering, inclusief de bestaande
archieven, worden niet automatisch verwijderd. De rotatie controleert de
checksum en bestandsidentiteit en verwerkt maximaal 60 bestanden per geplande run.

Bol vergelijkt met de laatste inhoud per winkel en bronproduct. Alleen de
waarnemingstijd en de importhash tellen niet mee bij die vergelijking.
Een nieuwe controle werkt de actuele prijs en controletermijn bij. Als de
vorige raw kopie al verlopen is, wordt een nieuwe basiswaarneming geschreven.
Vergelijk raw_inserted met updated_offers in de Bol-importsamenvatting.
