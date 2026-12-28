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
