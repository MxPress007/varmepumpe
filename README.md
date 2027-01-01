# Varmepumpe

Liten webapp for å styre en Toshiba varmepumpe (f.eks. RAS-25N4KVRG-ND) fra mobil eller PC,
hjemme og borte. Appen snakker med Toshibas skytjeneste – den samme som den offisielle appen
«Toshiba Home AC Control» bruker – via det uoffisielle biblioteket
[toshiba-ac](https://github.com/KaSroka/Toshiba-AC-control).

## Forutsetninger

1. Varmepumpen har WiFi-modul og er lagt til i «Toshiba Home AC Control».
2. Du har brukernavn og passord til den appen.

## Prøv uten varmepumpe (demo)

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
DEMO=1 .venv/bin/uvicorn app:app --port 8000
```

Åpne http://localhost:8000 og logg inn med passordet `demo`.

## Kjør mot ekte varmepumpe

```sh
SESSION_SECRET=en-lang-tilfeldig-tekst .venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000
```

Åpne siden og logg inn med samme brukernavn og passord som i «Toshiba Home AC Control».

For tilgang utenfra må appen ligge på en server med HTTPS. `Dockerfile` og `render.yaml`
er klare for f.eks. Render.

På mobilen: åpne adressen, og velg «Legg til på Hjem-skjerm» for å få den som en app.

## Sikkerhet

- Du logger inn med Toshiba-kontoen. Innloggingen lagres kryptert i en cookie i nettleseren
  din (kryptert med `SESSION_SECRET`), ikke på serveren.
- Toshiba sperrer kontoen etter noen få feil passord. Appen gjør derfor aldri et nytt
  innloggingsforsøk av seg selv – bare når du selv trykker «Logg inn» eller «Prøv igjen».
- Bruk alltid HTTPS når appen er tilgjengelig fra internett.

## Begrensninger

- Toshibas API er uoffisielt og kan endres uten varsel.
