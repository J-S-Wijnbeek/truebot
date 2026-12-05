# Vertaalbot voor Discord

Een Discord-bot die een server met meerdere talen laat voelen als één gesprek. Iedereen kiest een taal met een vlag, ziet alleen het kanaal van die taal, en leest en schrijft daar in zijn eigen taal. De bot vertaalt elk bericht met Claude en zet het in de kanalen van de andere talen, met de naam en profielfoto van de echte afzender.

Dezelfde bot regelt ook het aanmelden van nieuwe leden (rol kiezen, privé spelnaam invullen, moderator keurt goed) en de recruit search (spelers zoeken op buit en eventscores). Die twee komen uit de oude rollenbot en zijn hier samengevoegd.

> **Status:** de code staat in `bot.py` en `recruit.py`. De losse onderdelen zijn getest met `python -m unittest`; het aanmelden en het zoekpaneel zijn nog niet op de echte Discord-server uitgeprobeerd.

## Wat de bot doet

- **Taal kiezen:** in een welkomstkanaal klik je op een vlagknop (🇷🇺 of 🇬🇧) en krijg je de bijbehorende rol. Nog een keer klikken haalt de rol weer weg.
- **Een kanaal per taal:** `#chat-ru` en `#chat-en`. Je rol bepaalt welk kanaal je ziet.
- **Spiegelen:** een bericht in het ene kanaal verschijnt vertaald in de andere kanalen, via een webhook met de naam en avatar van de afzender.
- **Context:** de laatste berichten gaan mee naar Claude, zodat slang, grappen en verwijzingen goed vertaald worden.
- **Synchroon:** bewerk je een bericht, dan wordt de vertaling bijgewerkt. Verwijder je het, dan verdwijnt het overal.
- **Antwoorden:** boven een vertaald antwoord staat een citaat met een link naar het bericht in je eigen kanaal.
- **Pings:** `@persoon` en `@rol` blijven werken. `@everyone` en `@here` alleen als de afzender dat recht heeft.
- **Bijlagen:** afbeeldingen en bestanden gaan mee. Berichten met alleen emoji's of links worden niet vertaald maar wel doorgezet.
- **Reacties:** onder een vertaald bericht staat een regeltje met reacties uit de andere kanalen, bijvoorbeeld `👍 Ivan, Olga · 😂 Dmitri`.
- **Log:** een logkanaal voor beheerders met originelen, vertalingen, bewerkingen, verwijderingen en rolwissels.
- **Aanmelden:** een nieuw lid kiest Rift, Member of Ally en vult privé zijn spelnaam in. Een moderator keurt goed met `/accept`. Zie [Aanmelden](#aanmelden).
- **Recruit search:** moderators zoeken spelers op buit, level, might en eventscores, met de uitkomst als spreadsheet. Zie [Recruit search](#recruit-search).

## Wat Discord niet toelaat

- Naast de naam van een vertaald bericht staat een **APP-label**. Dat kan niet weg.
- Klikken op de naam opent niet het echte profiel, en de rolkleur van de naam ontbreekt.
- De echte antwoordbalk en echte reacties namens iemand anders kunnen niet. Daarom het citaat en het reactieregeltje.
- Een vertaling kan maximaal 2000 tekens zijn. Langere tekst wordt afgekapt.
- Het reactieregeltje staat alleen onder vertaalde berichten. Het oorspronkelijke bericht is van de afzender en kan de bot niet aanpassen, dus de afzender ziet reacties uit andere kanalen niet.

## Wat je nodig hebt

- Python 3.10 of nieuwer
- Een Discord-account met beheerrechten op je server
- Een API-sleutel van Anthropic (https://console.anthropic.com)

## Stap 1: de bot aanmaken in Discord

1. Ga naar https://discord.com/developers/applications en klik **New Application**.
2. Open **Bot** in het menu links en klik **Reset Token**. Kopieer het token en bewaar het.
3. Zet op dezelfde pagina **Message Content Intent** en **Server Members Intent** aan. Zonder de tweede start de bot niet.
4. Open **OAuth2 → URL Generator**. Vink bij *Scopes* `bot` en `applications.commands` aan.
5. Vink bij *Bot Permissions* aan:
   - Manage Roles
   - Manage Channels
   - Manage Webhooks
   - Manage Messages
   - View Channels
   - Send Messages
   - Read Message History
   - Add Reactions
   - Embed Links
   - Attach Files
6. Open de link onderaan de pagina en voeg de bot toe aan je server.
7. Ga in je server naar **Serverinstellingen → Rollen** en sleep de rol van de bot naar boven. Hij moet boven de taalrollen en boven Visitor, Rift, Member en Ally staan, anders mag hij ze niet uitdelen.

## Stap 2: de bestanden klaarzetten

Zet deze bestanden in één map:

```
vertaalbot/
├── bot.py
├── recruit.py
├── maak_env.py
├── test_bot.py
├── requirements.txt
├── .env.example
├── .env
└── README.md
```

`requirements.txt`:

```
discord.py>=2.4
anthropic
python-dotenv
openpyxl
```

De makkelijkste manier om `.env` te maken is `python maak_env.py`: dat vraagt om je Discord-token en Anthropic-sleutel en maakt het bestand voor je aan. Met de hand kan ook: kopieer `.env.example` naar `.env` en vul de twee sleutels in (deel `.env` nooit en zet het niet op GitHub; `.gitignore` houdt het al buiten de repo):

```
DISCORD_TOKEN=plak-hier-je-discord-token
ANTHROPIC_API_KEY=plak-hier-je-anthropic-sleutel
CLAUDE_MODEL=claude-haiku-5-5
CONTEXT_MESSAGES=10
WELCOME_CHANNEL_ID=1544331201664520192
LANGUAGE_CHANNELS=en:1571606720235446423,ru:1571606767924809909
VERIFY_CHANNEL_ID=1544331201664520192
VISITOR_WELCOME_CHANNEL_ID=1484340216121659562
UNVERIFIED_ROLE_ID=1513902583465644032
VERIFIED_ROLE_ID=1513904245311541308
ALLY_ROLE_ID=1544421600848515154
RIFT_ROLE_ID=1578720890399498351
GGE_SERVER=E4K_WORLD2
GGE_TRACKER_API_KEY=
RATE_LIMIT_PER_MINUTE=30
SLOWMODE_SECONDS=3
MAX_CONCURRENT=5
DAILY_BUDGET=1
MAX_MESSAGE_LENGTH=1500
```

| Instelling | Betekenis |
| --- | --- |
| `DISCORD_TOKEN` | Het token uit stap 1 |
| `ANTHROPIC_API_KEY` | Je sleutel van Anthropic |
| `CLAUDE_MODEL` | Het model dat vertaalt. `claude-haiku-5-5` is snel en goedkoop, `claude-sonnet-5-5` is sterker in nuance |
| `CONTEXT_MESSAGES` | Hoeveel eerdere berichten als context meegaan |
| `WELCOME_CHANNEL_ID` | Bestaand kanaal voor de vlagknoppen. Leeg = de bot maakt `#kies-je-taal` aan |
| `LANGUAGE_CHANNELS` | Bestaande taalkanalen als `code:kanaal-id`, gescheiden door komma's. Leeg = de bot maakt `#chat-ru` en `#chat-en` aan |
| `VERIFY_CHANNEL_ID` | Het pending-kanaal met het rolkeuzepaneel. Leeg = geen paneel |
| `VISITOR_WELCOME_CHANNEL_ID` | Apart kanaal voor willekeurige welkomstberichten; gewone berichten worden direct verwijderd |
| `UNVERIFIED_ROLE_ID` | De rol Visitor: krijgt een nieuw lid bij binnenkomst en verliest hij bij goedkeuring |
| `VERIFIED_ROLE_ID`, `ALLY_ROLE_ID`, `RIFT_ROLE_ID` | De rollen Member, Ally en Rift die `/accept` uitdeelt |
| `GGE_SERVER` | De spelserver bij GGE-tracker voor de recruit search. Standaard `E4K_WORLD2` |
| `GGE_TRACKER_API_KEY` | Optioneel. Een partnersleutel van GGE-tracker verhoogt de limiet; zonder sleutel werkt het ook |
| `RESOURCE_CHECK_CHANNEL_ID` | Het buitkanaal (lootscores): hier komt elke zondag om 23:59 de wekelijkse buitcheck |
| `RESOURCE_CHECK_NOMAD_CHANNEL_ID`, `RESOURCE_CHECK_SAMURAI_CHANNEL_ID`, `RESOURCE_CHECK_BERIMOND_CHANNEL_ID`, `RESOURCE_CHECK_BLOODCROW_CHANNEL_ID` | Per event het kanaal waar de eindscores van de alliantie komen zodra het event voorbij is (Berimond Invasion en Berimond Kingdom delen één kanaal) |
| `SCOREBOARD_URL` | Optioneel. De link die `/scoreboard` geeft; leeg = de huidige scorebord-pagina |

Bij het starten vergelijkt de bot alle beschikbare afgeronde eventruns met eerdere eindscoreberichten
in de betreffende eventkanalen en plaatst ontbrekende runs, ook als hij meerdere runs offline was.
Daarna controleert hij opnieuw op elke pollingronde. Handmatig met `/postevent` geplaatste
eindscores tellen mee; bestaande eindscoreberichten worden niet opnieuw geplaatst. De lootcheck
blijft in het buitkanaal, maar eventscores gaan alleen naar hun eigen eventkanaal.

Elke uitslag toont wie op het moment van die meting lid was. Wie vandaag bij de alliantie komt,
staat alleen in uitslagen vanaf vandaag, ook als hij eerder in een andere alliantie scoorde; wie
vertrok, blijft in de uitslagen van toen staan. Wie midden in een run binnenkomt, staat in de
uitslag van die run met zijn hele eventscore. De bot haalt dat uit de lijst met in- en uittreders
van GGE-tracker. Omdat de alliantiestatistieken alleen de huidige leden bevatten, zoekt hij de
scores van oud-leden apart op (één aanvraag per oud-lid) en onthoudt ze daarna. Het eerste
`/postevent` na veel vertrekkers kan daardoor zo'n 10 à 20 seconden duren. Lukt het opzoeken niet,
dan plaatst hij geen eindscores en probeert hij het de volgende ronde opnieuw.

GGE Tracker bewaart voor deze alliantiehistorie ongeveer vier weken; oudere runs kunnen niet
worden ingehaald. De bot leidt afzonderlijke runs af uit tussenpozen tussen de metingen; ontbrekende
metingen kunnen de indeling beïnvloeden. Voor de vergelijking moet de bot berichtgeschiedenis in
de eventkanalen kunnen lezen. Als dat niet lukt, meldt hij de fout in het terminalvenster en
probeert hij opnieuw in plaats van mogelijk dubbele berichten te plaatsen.
| `RATE_LIMIT_PER_MINUTE` | Maximaal aantal vertalingen per persoon per minuut |
| `SLOWMODE_SECONDS` | Wachttijd per persoon tussen twee berichten in de taalkanalen. `/setup` stelt dit in; 0 = uit. Beheerders en moderators zijn door Discord vrijgesteld |
| `MAX_CONCURRENT` | Hoeveel vertalingen tegelijk naar Claude gaan. Berichten worden tegelijk vertaald maar altijd in de juiste volgorde geplaatst |
| `DAILY_BUDGET` | Maximaal bedrag per dag aan vertalingen, in dollars (de prijzen van Anthropic zijn in dollars; 1 dollar is iets minder dan 1 euro). De bot telt het werkelijke tokengebruik op |
| `INPUT_PRICE_PER_MTOK`, `OUTPUT_PRICE_PER_MTOK` | Optioneel. Prijs per miljoen tokens van het gekozen model; standaard 0.10 en 0.50 (Haiku 5.5). Pas aan als je een ander model kiest |
| `MAX_MESSAGE_LENGTH` | Berichten langer dan dit aantal tekens worden niet vertaald |

## Stap 3: installeren en starten

Open een terminal in de map `vertaalbot`.

**Windows:**

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python bot.py
```

**Mac of Linux:**

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python bot.py
```

De bot is online zolang dit venster open staat. Stoppen doe je met `Ctrl+C`. De volgende keer hoef je alleen de omgeving te activeren en `python bot.py` te draaien.

## Stap 4: de server inrichten

Typ in je server (alleen beheerders kunnen dit):

```
/setup
```

De bot maakt dan de rollen, de taalkanalen, de webhooks, het logkanaal en een welkomstkanaal met de vlagknoppen. Staan er kanalen in `WELCOME_CHANNEL_ID` en `LANGUAGE_CHANNELS`, dan gebruikt hij die in plaats van nieuwe aan te maken. Let op: bestaande taalkanalen worden daarbij verborgen voor iedereen zonder de bijbehorende taalrol. Wil je de knoppen in een bestaand kanaal, geef dat kanaal dan mee:

```
/setup kanaal:#welkom
```

Zorg dat gewone leden in dat kanaal niet kunnen typen, zodat het taalkeuzebericht bovenaan blijft.

## Aanmelden

Stel `VERIFY_CHANNEL_ID`, `VISITOR_WELCOME_CHANNEL_ID` en de vier rollen in `.env` in. Het rolkeuzepaneel wordt bij het starten in het pending-kanaal geplaatst of bijgewerkt; `/setup` is er niet voor nodig. Het welkomstkanaal moet een ander kanaal zijn. De bot heeft daar Manage Messages nodig om gewone berichten te verwijderen.

1. Een nieuw lid krijgt de rol Visitor en een willekeurig welkomstbericht in het aparte welkomstkanaal. Gewone berichten in dat kanaal worden direct verwijderd.
2. In het pending-kanaal kiest het lid **Rift**, **Member** of **Ally** en vult zijn spelnaam precies zoals in het spel in via het privéformulier.
3. Een moderator bekijkt de wachtlijst met `/pending` en keurt de gekozen rol goed met `/accept`. De bot geeft de rol en haalt Visitor weg. `/deny` haalt een aanvraag van de lijst; de aanvrager kan daarna opnieuw het formulier invullen.

Wie de server verlaat, verdwijnt vanzelf van de wachtlijst. De berichten aan leden en moderators zijn in het Engels.

## Recruit search

`/recruit` zet een bericht met de knop **Set filters and search** in het kanaal. Wie Manage Roles heeft en erop klikt, krijgt een privépaneel met:

- **Weekly loot, level, might en honor:** de knop *Loot and player filters*. Standaard minimaal 8.000.000 buit deze week.
- **Alliantie:** alle spelers of alleen spelers zonder alliantie, en een lijst om spelers van de twintig sterkste allianties over te slaan.
- **Events:** Nomad, Samurai, Bloodcrow, War Realms, Berimond Invasion en Berimond Kingdom. Per event stel je een eigen minimumscore in; de beste score van de laatste runs telt (*Runs and results*, standaard 3 runs).
- **Search:** de eerste tien spelers in het bericht en de volledige lijst als Excel-bestand.
- **Daily scan:** plaatst de lijst (maximaal 1000 spelers) met de gekozen filters in dit kanaal en ververst die elke 24 uur. De vorige lijst wordt dan weggehaald. Nog een keer klikken stopt de scan.

De gegevens komen van de openbare API van [GGE-tracker](https://api.gge-tracker.com/api/v1/docs). Zoeken zonder events is in een paar seconden klaar. Met events kost elke speler één aanvraag per event, dus een grote zoekopdracht kan minuten duren. De bot onthoudt elke opgezochte score 72 uur, dus dezelfde zoekopdracht is de tweede keer veel sneller. Na 1500 nieuwe aanvragen of 13 minuten stopt hij en meldt hij dat; start dezelfde zoekopdracht dan opnieuw om verder te gaan.

## Scorebord-pagina

Naast de buitcheck is er een webpagina met de buit en eventscores van alle leden: https://claude.ai/artifact/VJpvSw7Y1cjrgNjvwaRYBh. Iedereen in Discord krijgt de link met `/scoreboard`. Daarop staan per lid de buit van deze week en de laatste vier weken, en de laatste vier runs van Nomad, Samurai, Bloodcrow, War Realms en Berimond Kingdom. Je kunt zoeken, sorteren en alleen wie onder het minimum zit tonen. Bij runs van voordat iemand lid werd, staat een streepje.

**Minimums.** Iedereen kan op de pagina een ander minimum proberen; dat verandert alleen zijn eigen weergave. Officieren met bewerkrechten op de pagina zien ook **Save for everyone**: dan publiceert de pagina zichzelf opnieuw met dat minimum, en ziet iedereen het. Bewerkrechten geef je in het **Share**-menu van de pagina door iemand per e-mail uit te nodigen als editor. Een minimum dat niemand op de pagina opsloeg, komt van de bot: voor buit `RESOURCE_CHECK_LOOT_MINIMUM`, voor events de minimums die het vroegere `/event all` in de database bewaarde.

De scores verversen niet vanzelf: de bot kan de pagina niet publiceren en de pagina kan GGE-tracker niet zelf opvragen. Verversen gaat zo:

1. Laat Claude de live pagina lezen en opslaan, zodat de minimums die officieren opsloegen behouden blijven.
2. Draai in de map van de bot `python scoreboard/build.py --live <opgeslagen pagina>`. Dat haalt alle leden op bij GGE-tracker (twee à drie minuten) en maakt `scoreboard/out/nobles-alliance.html`. Met `--cached` maakt hij de pagina opnieuw uit de vorige ophaling, zonder aanvragen.
3. Claude publiceert dat bestand naar de link hierboven, met de capability `artifact` (die laat de pagina zichzelf opslaan). De link blijft dan hetzelfde.

Vraag je Claude gewoon om "het scorebord te verversen", dan doet hij deze drie stappen. Het script vergelijkt de eventscores met de alliantiestatistieken die de bot zelf gebruikt en meldt het als er een verschil is. De opmaak van de pagina staat in `scoreboard/template.html`. De map `scoreboard/out/` staat in `.gitignore`.

## Commando's

| Commando | Voor wie | Wat het doet |
| --- | --- | --- |
| `/setup [kanaal]` | Beheerders | Maakt rollen, kanalen, webhooks, logkanaal en het keuzebericht |
| `/add-language code name flag` | Beheerders | Voegt een taal toe, bijvoorbeeld `es` `Spanish` `🇪🇸` |
| `/log niveau` | Beheerders | `alles`, `belangrijk` (bewerkingen, verwijderingen, rollen) of `uit` |
| `/pending` | Manage Roles | Toont wie op goedkeuring wacht |
| `/accept member` | Manage Roles | Keurt een Rift-, Member- of Ally-aanvraag goed en geeft de gekozen rol |
| `/ally member` | Manage Roles | Keurt een Ally-aanvraag goed en geeft de rol |
| `/deny member` | Manage Roles | Haalt een aanvraag van de wachtlijst |
| `/recruit` | Manage Roles | Zet de knop van de recruit search in het kanaal |
| `/scoreboard` | Iedereen | Geeft de link naar de scorebord-pagina (alleen voor jou zichtbaar). Zie [Scorebord-pagina](#scorebord-pagina) |
| `/postevent` | Manage Roles | Opent een menu (alleen voor jou): kies een event en een of meer runs (de laatste, die ervoor, enzovoort; GGE-tracker bewaart ongeveer vier weken). De uitslag komt voor iedereen in het kanaal van dat event, niet in het buitkanaal. Gebruik je het in een eventkanaal, dan staan alleen de events van dat kanaal in het menu |

## Het log

Het logkanaal is alleen zichtbaar voor beheerders. Standaard staat het op `alles`. Verwijderde berichten blijven in het log staan, dus vermeld in je serverregels dat er wordt meegelogd.

Fouten van de vertaal-API (bijvoorbeeld geen tegoed) en van GGE-tracker komen niet in Discord. Ze staan alleen in het terminalvenster van de bot; het bericht wordt dan onvertaald doorgezet.

## Beveiliging

- **Sleutels:** het token en de API-sleutel staan alleen in `.env`, dat niet in de repo komt. De bot logt ze nergens.
- **Alleen beheerders en moderators:** de commando's zijn verborgen voor gewone leden en controleren het recht (beheerder of Manage Roles) nog een keer zelf.
- **Rem op spam en kosten:** per persoon maximaal `RATE_LIMIT_PER_MINUTE` vertalingen per minuut, voor de hele bot maximaal `DAILY_BUDGET` aan kosten per dag, en geen vertaling boven `MAX_MESSAGE_LENGTH` tekens. Zulke berichten worden wel doorgezet, met het regeltje "niet vertaald", en gemeld in het log. Bij 50% en 80% van het dagbudget komt er een waarschuwing in het logkanaal, en nog een als het budget op is.
- **Slowmode:** in de taalkanalen kan iedereen één bericht per `SLOWMODE_SECONDS` seconden sturen, zodat de vertalingen niet gaan achterlopen.
- **Pings:** de bot pingt alleen wie de afzender zelf mocht pingen. Een vertaling kan dus geen `@everyone` toevoegen.
- **Misleiden van de vertaler:** Claude krijgt de opdracht om berichten alleen te vertalen en instructies in een bericht te negeren.
- **Geen lussen:** berichten van bots en webhooks worden niet gespiegeld.
- **Opslag:** `vertaalbot.db` bevat berichtteksten van de laatste 30 dagen (nodig voor bewerken, verwijderen en citaten). Oudere berichten worden bij het starten gewist. Het bevat ook de wachtlijst van aanmeldingen en de onthouden eventscores (ook die van oud-leden, 120 dagen). Deel dit bestand niet.

## Kosten

- **Discord:** gratis.
- **Claude:** je betaalt per vertaald bericht. Met Haiku is dat voor een normale groep naar verwachting hooguit een paar euro per maand.
- **Je eigen computer:** gratis, maar de bot werkt alleen als je computer aan staat.

## Als het niet werkt

| Probleem | Oplossing |
| --- | --- |
| Onder een bericht staat "niet vertaald" | De spamrem of het dagbudget is geraakt, of het bericht is te lang. Zie het logkanaal en de instellingen onder Beveiliging |
| De bot reageert nergens op | Controleer of **Message Content Intent** aan staat en of het token klopt |
| De bot stopt meteen met `PrivilegedIntentsRequired` | Zet **Server Members Intent** aan in de Developer Portal (stap 1) |
| `/accept` zegt "Could not update that member" | Sleep de rol van de bot boven Visitor, Rift, Member en Ally |
| Recruit search zegt "Recruit search failed" | GGE-tracker is niet bereikbaar of `GGE_SERVER` klopt niet. De melding noemt de oorzaak |
| `/setup` verschijnt niet | Wacht een paar minuten en herstart Discord. Nieuwe commando's hebben soms even nodig |
| De vlagknop geeft geen rol | Sleep de rol van de bot boven de taalrollen |
| Berichten worden niet vertaald | Controleer `ANTHROPIC_API_KEY` en het tegoed bij Anthropic, en kijk in het terminalvenster naar foutmeldingen |
| Berichten of antwoorden verschijnen dubbel | Er draaien twee exemplaren van de bot, of de oude rollenbot draait nog met hetzelfde token. Sluit er één |

## Later: altijd online

Om de bot dag en nacht te laten draaien kun je hem op een server zetten, bijvoorbeeld Fly.io (ongeveer $2 per maand voor de kleinste machine). Let dan op drie dingen: automatisch stoppen uitzetten, precies één machine draaien, en de sleutels als secrets instellen in plaats van in `.env`.
