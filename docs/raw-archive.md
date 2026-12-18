# Ruwe scraperdata

De workflow database-archive-e-pilot.yml in curedplant. draait vier keer per dag
op de Windows-runner. De grens voor raw_shop_scrapes blijft 30 dagen.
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
met de kopie, inclusief tijdstip en payload. Records jonger dan 30 dagen,
stagingverwijzingen en ingevulde dagelijkse EAN-bewijzen blijven beschermd.
De planmodus gebruikt dezelfde selectie. Een gemarkeerd bestand wordt niet
automatisch opnieuw verwerkt als een koppeling later vervalt. Bij een afwijking
in het bestandsformaat of de controlesom stopt de verwerking. Onderzoek dan
het manifest en de schijf voordat je de workflow hervat. Verwijder geen
checkpointbestanden om een herstart te forceren.

De prijsretentie en de levensduur van bestaande bestanden op E: zijn ongewijzigd.
