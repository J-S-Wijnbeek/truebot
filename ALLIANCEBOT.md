# Alliantiebot

Een losse Discord-bot met de alliantietools, voor andere allianties tegen 5 euro per maand per server. Hij gebruikt dezelfde code als de Vertaalbot (`alliance.py` en de GGE-tracker client in `recruit.py`), maar zonder vertalen, recruit search en aanmelden. De Vertaalbot van NOBLES blijft los daarvan gewoon draaien.

> **Status:** de code staat in `alliancebot.py` en is getest met `python -m unittest test_alliancebot`. De bot is nog niet op een echte Discord-server uitgeprobeerd.

## Wat een alliantie krijgt

- **Wekelijkse buitcheck** in een eigen kanaal, op een dag en tijd naar keuze, met een spreadsheet en wie onder het minimum zit.
- **Eindscores van events** (Nomad, Samurai, Berimond, Bloodcrow): komen vanzelf in het kanaal van het event zodra het afgelopen is.
- **`/postevent`**: uitslagen van eerdere runs met de hand plaatsen.
- **Scorebord-pagina** (`/scoreboard`): een webpagina met de buit en eventscores van elk lid, zoals die van NOBLES. Zie [Scorebord-pagina](#scorebord-pagina).
- **`/player`, `/events`, `/nomad`, `/samurai`, `/berimond`, `/bloodcrow`, `/resourcecheck`**: opzoeken, alleen zichtbaar voor wie het vraagt.

Elke server heeft zijn eigen alliantie, wereld, tijdzone, minimum en kanalen. De bot kan alleen posten in kanalen van de server zelf.

## Stap 1: een nieuwe Discord-applicatie

Dit is een andere bot dan de Vertaalbot, met een eigen naam, profielfoto en token.

1. Ga naar https://discord.com/developers/applications en klik **New Application**.
2. Open **Bot**, klik **Reset Token** en bewaar het token. **Public Bot** moet aan staan, anders kunnen klanten hem niet toevoegen. De privileged intents (Message Content, Server Members) zijn niet nodig.
3. Zet onder **General Information** een link naar je **Terms of Service** en **Privacy Policy**. Discord vraagt dat bij verificatie en voor abonnementen, en klanten mogen weten wat je bewaart (spelersnamen en scores van GGE-tracker, server- en kanaal-ID's).

## Stap 2: `.env`

Zet in `.env` (zie `.env.example`):

| Instelling | Betekenis |
| --- | --- |
| `ALLIANCE_BOT_TOKEN` | Het token uit stap 1 |
| `ALLIANCE_BOT_HOME_GUILD_ID` | Je eigen server. Alleen daar staan `/activate`, `/deactivate` en `/subscriptions`, en daar is de bot altijd actief |
| `ALLIANCE_BOT_TRIAL_DAYS` | Gratis dagen na de eerste `/setup` (standaard 7, 0 = geen proef). Eén keer per server, en niet voor een server die al eens betaald heeft |
| `ALLIANCE_BOT_SUBSCRIBE_TEXT` | Hoe klanten betalen, bijvoorbeeld `€5 per month: pay at https://ko-fi.com/... and DM @jouwnaam your server ID.` |
| `ALLIANCE_BOT_SKU_ID` | Leeg laten tot de bot geverifieerd is (zie [Later](#later-betalen-via-discord)) |
| `GGE_TRACKER_API_KEY` | Optioneel, dezelfde als bij de Vertaalbot |

## Stap 3: starten

```
python alliancebot.py
```

In het terminalvenster staat de **uitnodigingslink** met de juiste rechten (View Channels, Send Messages, Embed Links, Attach Files, Read Message History, Manage Channels). Die geef je aan klanten. Voeg de bot eerst zelf toe aan je eigen server.

De bot moet dag en nacht aan staan, anders komen buitchecks en uitslagen niet. Zet hem op een server zodra er klanten zijn (zie [Altijd online](#altijd-online)).

## Een nieuwe klant

1. De alliantie voegt de bot toe met de uitnodigingslink. Jij krijgt een privébericht van de bot.
2. De **eigenaar van de server** (of jij) draait `/setup` met de alliantienaam en de wereld. De bot zoekt de alliantie op bij GGE-tracker en maakt de categorie **Alliance tools** met vijf kanalen. Wie al kanalen heeft, kiest die in de kanaalopties. De proefperiode begint.
3. De alliantie betaalt jou 5 euro. Jij draait in je eigen server `/activate`, kiest de server uit de lijst en laat `days` op 30. Betaalt hij vóór het einde, dan komen de dagen erbij. De eigenaar krijgt een bevestiging.
4. Drie dagen voor het einde krijgt de eigenaar een herinnering. Is de tijd om, dan pauzeren de buitcheck en de uitslagen, en krijgen jij en de eigenaar een bericht. Instellingen en geschiedenis blijven bewaard.

`/subscriptions` toont alle servers met hun alliantie en tot wanneer ze betaald hebben.

**`/setup` opnieuw** kan altijd: lege opties houden hun waarde. Een andere alliantie of wereld begint met een lege buitgeschiedenis. Uitslagen van events die al voorbij waren toen de alliantie werd gekoppeld, plaatst de bot niet vanzelf; daar is `/postevent` voor.

`/setup` is in Discord alleen zichtbaar voor beheerders, en de bot laat alleen de servereigenaar en jou toe. Wil je zelf `/setup` doen in de server van een klant, dan moet je daar beheerder zijn.

## Commando's

| Commando | Voor wie | Wat het doet |
| --- | --- | --- |
| `/setup` | Servereigenaar of jij | Koppelt de alliantie en zet de kanalen klaar |
| `/subscription` | Manage Server | Toont of de bot actief is en tot wanneer |
| `/scoreboard` | Iedereen | De link naar de scorebord-pagina, alleen voor jou. Met `new_link` (Manage Server) een nieuwe link; de oude werkt dan niet meer |
| `/minimum board amount` | Manage Roles | Het minimum voor buit of een event, bijvoorbeeld `Nomad` `25M`; `0` = geen. Het buitminimum geldt ook voor de wekelijkse buitcheck |
| `/resourcecheck` | Iedereen | De buitcheck van dit moment, alleen voor jou (één keer per minuut) |
| `/player`, `/events` | Manage Roles | Een speler opzoeken |
| `/nomad`, `/samurai`, `/berimond`, `/bloodcrow` | Manage Roles | De laatste scores van dat event, alleen voor jou |
| `/postevent` | Manage Roles | Uitslagen van eerdere runs plaatsen |
| `/activate server days` | Jij, in je eigen server | Zet een server aan voor zoveel dagen |
| `/deactivate server` | Jij, in je eigen server | Zet een server meteen uit |
| `/subscriptions` | Jij, in je eigen server | Alle servers en hun status |

## Scorebord-pagina

Dezelfde pagina als het scorebord van NOBLES: per lid de buit van deze week en van de laatste vier buitchecks, en de laatste vier afgelopen runs van Nomad, Samurai, Bloodcrow, War Realms en Berimond Kingdom. Zoeken, sorteren, alleen wie onder het minimum zit, en zelf een ander minimum proberen werken hetzelfde. Een streepje betekent: toen nog geen lid.

Het verschil met NOBLES: de bot maakt en ververst de pagina zelf, er komt geen Claude aan te pas.

- **De link** komt met `/scoreboard` en ziet eruit als `https://jsw-alliance-bot.fly.dev/s/<sleutel>`. Iedereen met de link kan de pagina openen; de sleutel is niet te raden. Lekt hij uit, dan maakt `/scoreboard new_link:True` een nieuwe en werkt de oude niet meer.
- **Minimums** zetten officieren in Discord met `/minimum`, in plaats van met "Save for everyone" op de pagina.
- **Verversen** gaat vanzelf: een pagina is hooguit een kwartier oud. Elke keer kost dat drie aanvragen bij GGE-tracker, hoeveel mensen hem ook openen. Het scorebord van NOBLES vroeg zes aanvragen per lid.
- **Buitweken** zijn de wekelijkse buitchecks van de bot. Bij een nieuwe klant is die kolom dus eerst leeg ("This week" werkt meteen) en vult hij zich week na week.
- **Eventruns** komen uit de alliantiestatistieken van GGE-tracker (ongeveer vier weken). De bot bewaart elke afgelopen run die hij ziet, zodat er ook oudere runs blijven staan.
- **Zonder abonnement** toont de link alleen dat het scorebord gepauzeerd is.
- **Privacy**: de pagina laadt niets van buiten (ook geen lettertypes van Google) en geeft de link niet door aan sites waar je naartoe klikt.

De pagina's werken alleen als `ALLIANCE_BOT_PUBLIC_URL` is ingesteld; op Fly staat dat al in `fly.alliancebot.toml`. Lokaal kun je hem proberen met `ALLIANCE_BOT_PUBLIC_URL=http://localhost:8080`.

## Later: betalen via Discord

Discord kan zelf abonnementen verkopen, maar alleen voor geverifieerde bots, en verificatie kun je pas aanvragen vanaf ongeveer 75 servers. De app moet dan ook van een Developer Team zijn. Discord regelt dan de betaling en de btw en houdt een deel van de opbrengst.

Zodra het kan:

1. Maak in de Developer Portal onder **Monetization → SKUs** een **server-abonnement** van ongeveer 5 euro per maand (Discord werkt met vaste prijsstappen).
2. Zet het ID in `ALLIANCE_BOT_SKU_ID` en herstart.

Een server zonder toegang krijgt dan een abonneerknop. Servers die je met `/activate` aanzette, blijven werken tot hun einddatum. Daarna verlengen ze via Discord.

## Altijd online (Fly.io)

Op je eigen computer werkt de bot alleen als die aan staat. Deze map heeft alles om hem als eigen Fly-app te draaien, los van de DiscordIdSaveBot:

- `Dockerfile.alliancebot`: de image, met alleen `alliance.py`, `recruit.py`, `alliancebot.py` en `scorepage.py`/`scorepage.html`.
- `fly.alliancebot.toml`: één `shared-cpu-1x`-machine met 512 MB in Amsterdam, met een volume `/data` voor de database en het log, en een webadres voor de scorebord-pagina's. De machine stopt nooit vanzelf, ook niet als niemand een pagina opent.
- `.dockerignore`: houdt `.env`, databases en logs buiten de image.

**Eenmalig**, in deze map:

```
fly auth login
fly apps create jsw-alliance-bot
fly volumes create alliancebot_data --region ams --size 1 -a jsw-alliance-bot -y
fly secrets set -a jsw-alliance-bot ALLIANCE_BOT_TOKEN=<token> ALLIANCE_BOT_HOME_GUILD_ID=<id van je server> "ALLIANCE_BOT_SUBSCRIBE_TEXT=<hoe klanten betalen>"
fly deploy -c fly.alliancebot.toml --ha=false
```

Is de naam `jsw-alliance-bot` bezet, kies dan een andere en zet die in `fly.alliancebot.toml` op twee plekken: bovenaan bij `app`, en in `ALLIANCE_BOT_PUBLIC_URL` (het adres van de scorebord-pagina's). Na het starten staat de uitnodigingslink in `fly logs -a jsw-alliance-bot`.

**Na een wijziging in de code:** `fly deploy -c fly.alliancebot.toml --ha=false`.

- **Precies één machine.** Twee exemplaren zouden alles dubbel posten. `--ha=false` zorgt daarvoor; controleer het met `fly status -a jsw-alliance-bot`.
- **De database** staat op het volume en blijft bij elke deploy bewaard. Daarin staan de instellingen en abonnementen van alle klanten. Fly maakt dagelijks snapshots van volumes (`fly volumes snapshots list`), maar maak bij betalende klanten ook zelf af en toe een reservekopie.
- **Grootte.** Gemeten: ongeveer 61 MB geheugen bij 100 allianties. 512 MB is ruim genoeg voor honderden; de grens is Discord (100 servers zonder verificatie).

## Kosten en opbrengst

Deze bot gebruikt geen Claude en kost dus niets per bericht. De kosten zijn de hosting. GGE-tracker is gratis, maar elke server kost elke tien minuten een aanvraag. De bot houdt zichzelf onder 5 aanvragen per seconde voor alle servers samen (GGE-tracker staat er anoniem 6 toe). De wekelijkse buitchecks lopen tot acht tegelijk, zodat ook 200 allianties op zondag 23:59 binnen ongeveer een minuut klaar zijn, vóór de reset van de buit. Vraag GGE-tracker bij veel klanten om een partnersleutel en of commercieel gebruik mag.

## Opslag

`alliancebot.db` bevat per server de instellingen, het abonnement, de buitgeschiedenis (twaalf weken) en welke uitslagen geplaatst zijn, plus onthouden eventscores van spelers (30 dagen). `alliancebot.log` bevat het log. Beide staan in `.gitignore`.
