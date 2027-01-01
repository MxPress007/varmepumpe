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

Sett miljøvariablene i `.env.example` (aldri legg dem i koden), og start:

```sh
TOSHIBA_USER=... TOSHIBA_PASS=... APP_PASSWORD=... .venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000
```

For tilgang utenfra må appen ligge på en server med HTTPS. `Dockerfile` og `render.yaml`
er klare for f.eks. Render: lag tjenesten fra dette repoet og fyll inn de tre variablene.

På mobilen: åpne adressen, og velg «Legg til på Hjem-skjerm» for å få den som en app.

## Sikkerhet

- Alt bak `/api` krever innlogging med `APP_PASSWORD`; ti feil på rad gir fem minutters sperre.
- Toshiba-passordet ligger bare som miljøvariabel på serveren og sendes aldri til nettleseren.
- Bruk alltid HTTPS når appen er tilgjengelig fra internett.

## Begrensninger

- Toshibas API er uoffisielt og kan endres uten varsel.
- Koblingen mot Toshibas sky er ikke testet mot en ekte varmepumpe ennå – bare i demomodus.
