"""Varmepumpe – liten webapp for å styre Toshiba varmepumper over internett.

Snakker med Toshibas skytjeneste (samme som appen «Toshiba Home AC Control»)
via biblioteket toshiba-ac. Brukeren logger inn med Toshiba-kontoen sin i appen.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import json
import logging
import os
import time
import typing as t
from contextlib import asynccontextmanager
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from toshiba_ac.device import ToshibaAcDevice
from toshiba_ac.device.fcu_state import ToshibaAcFcuState
from toshiba_ac.device.properties import (
    ToshibaAcFanMode,
    ToshibaAcMeritA,
    ToshibaAcMeritB,
    ToshibaAcMode,
    ToshibaAcPowerSelection,
    ToshibaAcStatus,
    ToshibaAcSwingMode,
)
from toshiba_ac.device_manager import ToshibaAcDeviceManager
from toshiba_ac.utils.http_api import ToshibaAcHttpApiAuthError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("varmepumpe")

STATIC = Path(__file__).parent / "static"

DEMO = os.environ.get("DEMO", "") == "1"

COOKIE = "vp_session"
SESSION_DAYS = 90
TEMP_RANGE = (17, 30)
TEMP_RANGE_8C = (5, 13)
LOGIN_TIMEOUT = 60
MAX_SESSIONS = 5
RETRY_WAIT = 60

# Nøkkelen som krypterer innloggingen i nettleseren. Den utledes fra en miljøvariabel slik at
# innloggingen overlever omstart; uten noen av dem må man logge inn på nytt etter hver omstart.
_key_source = os.environ.get("SESSION_SECRET") or os.environ.get("APP_PASSWORD")
FERNET = Fernet(
    base64.urlsafe_b64encode(hashlib.sha256(b"vp-cookie\0" + _key_source.encode()).digest())
    if _key_source
    else Fernet.generate_key()
)


# --------------------------------------------------------------------------
# Innlogging
# --------------------------------------------------------------------------


def seal(username: str, password: str) -> str:
    return FERNET.encrypt(json.dumps({"u": username, "p": password}).encode()).decode()


def unseal(token: str | None) -> tuple[str, str] | None:
    if not token:
        return None
    try:
        data = json.loads(FERNET.decrypt(token.encode(), ttl=SESSION_DAYS * 86400))
        return str(data["u"]), str(data["p"])
    except (InvalidToken, ValueError, KeyError):
        return None


class LoginThrottle:
    """Sperrer innlogging i fem minutter etter ti feil på rad."""

    MAX_FAILS = 10
    LOCK_SECONDS = 300

    def __init__(self) -> None:
        self.fails = 0
        self.locked_until = 0.0

    def locked(self) -> bool:
        return time.time() < self.locked_until

    def fail(self) -> None:
        self.fails += 1
        if self.fails >= self.MAX_FAILS:
            self.locked_until = time.time() + self.LOCK_SECONDS
            self.fails = 0

    def ok(self) -> None:
        self.fails = 0


throttle = LoginThrottle()


# --------------------------------------------------------------------------
# Kobling mot Toshiba
# --------------------------------------------------------------------------


class _DemoAmqp:
    """Later som den er Toshibas sky: en kommando kommer rett tilbake som ny tilstand."""

    def __init__(self) -> None:
        self.device: ToshibaAcDevice | None = None

    async def send_message(self, message: str) -> None:
        payload = ast.literal_eval(message)["payload"]
        await asyncio.sleep(0.3)
        assert self.device
        await self.device.handle_cmd_fcu_from_ac(payload)


def _demo_device() -> ToshibaAcDevice:
    state = ToshibaAcFcuState()
    state.ac_status = ToshibaAcStatus.ON
    state.ac_mode = ToshibaAcMode.HEAT
    state.ac_temperature = 22
    state.ac_fan_mode = ToshibaAcFanMode.AUTO
    state.ac_swing_mode = ToshibaAcSwingMode.OFF
    state.ac_power_selection = ToshibaAcPowerSelection.POWER_100
    state.ac_merit_a = ToshibaAcMeritA.OFF
    state.ac_merit_b = ToshibaAcMeritB.OFF
    state.ac_indoor_temperature = 21
    state.ac_outdoor_temperature = -4
    amqp = _DemoAmqp()
    device = ToshibaAcDevice(
        "Stue (demo)", "demo", "demo-ac", "demo-ac", state.encode(), "demo", "fc00", "2", amqp, None  # type: ignore[arg-type]
    )
    amqp.device = device
    return device


class Account:
    """Én Toshiba-konto og forbindelsen til den.

    Viktig: Toshiba sperrer kontoen etter noen få feil passord. Derfor gjøres det aldri et nytt
    innloggingsforsøk automatisk – bare når brukeren selv ber om det.
    """

    def __init__(self, username: str, password: str) -> None:
        self.username = username
        self.password = password
        self.manager: ToshibaAcDeviceManager | None = None
        self.devices: dict[str, ToshibaAcDevice] = {}
        self.error: str | None = None
        self.auth_failed = False
        self.connecting = False
        self.last_attempt = 0.0
        self.last_used = time.time()
        self.task: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        return bool(self.devices) and not self.error

    def start(self) -> asyncio.Task[None]:
        """Ett tilkoblingsforsøk. Kalles bare ved innlogging, første forespørsel etter omstart, eller «Prøv igjen»."""
        if self.connecting and self.task:
            return self.task
        self.connecting = True
        self.error = None
        self.last_attempt = time.time()
        self.task = asyncio.create_task(self._connect())
        return self.task

    async def _connect(self) -> None:
        try:
            if DEMO:
                device = _demo_device()
                self.devices = {device.ac_unique_id: device}
                return
            self.manager = ToshibaAcDeviceManager(self.username, self.password)
            await self.manager.connect()
            devices = await self.manager.get_devices()
            self.devices = {d.ac_unique_id: d for d in devices}
            self.error = None if devices else "Fant ingen varmepumper på Toshiba-kontoen."
            log.info("Koblet til Toshiba, %d enhet(er)", len(devices))
        except ToshibaAcHttpApiAuthError as e:
            self.auth_failed = True
            self.error = f"Toshiba godtok ikke brukernavn eller passord. ({e})"
            rejected[_account_key(self.username, self.password)] = (time.time(), self.error)
            log.warning("Innlogging hos Toshiba avvist: %s", e)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.error = f"Får ikke kontakt med Toshiba: {e}"
            log.error("Tilkobling feilet: %s: %s", type(e).__name__, e)
        finally:
            self.connecting = False

    async def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
        if self.manager:
            try:
                await self.manager.shutdown()
            except Exception:  # noqa: BLE001
                log.exception("Feil under nedkobling")


accounts: dict[str, Account] = {}
# Brukernavn/passord som Toshiba har avvist (nøkkel -> tidspunkt og melding). Disse prøves aldri
# igjen av seg selv; bare innloggingsskjemaet kan prøve dem på nytt, og da tidligst etter RETRY_WAIT.
rejected: dict[str, tuple[float, str]] = {}
LOGGED_OUT = {"Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=strict"}


def _account_key(username: str, password: str) -> str:
    return hashlib.sha256(f"{username}\0{password}".encode()).hexdigest()


async def get_account(username: str, password: str) -> Account:
    key = _account_key(username, password)
    account = accounts.get(key)
    if not account:
        if len(accounts) >= MAX_SESSIONS:
            oldest = min(accounts, key=lambda k: accounts[k].last_used)
            await accounts.pop(oldest).stop()
        account = accounts[key] = Account(username, password)
    account.last_used = time.time()
    return account


async def drop_account(account: Account) -> None:
    accounts.pop(_account_key(account.username, account.password), None)
    await account.stop()


async def require_account(request: Request) -> Account:
    creds = unseal(request.cookies.get(COOKIE))
    if not creds:
        raise HTTPException(401, "Ikke innlogget", headers=LOGGED_OUT)
    if _account_key(*creds) in rejected:
        # Passordet er trolig byttet. Ikke prøv det igjen – slett innloggingen og be om en ny.
        raise HTTPException(401, "Ikke innlogget", headers=LOGGED_OUT)
    account = await get_account(*creds)
    if not account.last_attempt:
        # Serveren har startet på nytt siden sist: koble til én gang med de lagrede opplysningene.
        account.start()
    return account


def _name(value: t.Any) -> str | None:
    return value.name if value is not None and value.value is not None else None


def _names(values: t.Iterable[t.Any]) -> list[str]:
    return [v.name for v in values if v.value is not None]


def _in_8c(mode: ToshibaAcMode, merit_a: ToshibaAcMeritA) -> bool:
    return mode == ToshibaAcMode.HEAT and merit_a == ToshibaAcMeritA.HEATING_8C


def serialize(device: ToshibaAcDevice) -> dict[str, t.Any]:
    supported = device.supported.for_ac_mode(device.ac_mode)
    lo, hi = TEMP_RANGE_8C if _in_8c(device.ac_mode, device.ac_merit_a) else TEMP_RANGE
    energy = device.ac_energy_consumption
    return {
        "id": device.ac_unique_id,
        "name": device.name,
        "power": _name(device.ac_status),
        "mode": _name(device.ac_mode),
        "temperature": device.ac_temperature,
        "indoor": device.ac_indoor_temperature,
        "outdoor": device.ac_outdoor_temperature,
        "fan": _name(device.ac_fan_mode),
        "swing": _name(device.ac_swing_mode),
        "power_selection": _name(device.ac_power_selection),
        "merit_a": _name(device.ac_merit_a),
        "merit_b": _name(device.ac_merit_b),
        "energy_wh": energy.energy_wh if energy else None,
        "temp_min": lo,
        "temp_max": hi,
        "supported": {
            "mode": _names(device.supported.ac_mode),
            "fan": _names(supported.ac_fan_mode),
            "swing": _names(supported.ac_swing_mode),
            "power_selection": _names(supported.ac_power_selection),
            "merit_a": _names(supported.ac_merit_a),
            "merit_b": _names(supported.ac_merit_b),
        },
    }


def _pick(enum: type[t.Any], raw: t.Any, allowed: t.Iterable[t.Any], label: str) -> t.Any:
    try:
        value = enum[str(raw)]
    except KeyError:
        raise HTTPException(400, f"Ukjent verdi for {label}: {raw}") from None
    if value.value is None or value not in allowed:
        raise HTTPException(400, f"{label} «{raw}» støttes ikke av denne varmepumpen i valgt modus")
    return value


def build_command(device: ToshibaAcDevice, body: dict[str, t.Any]) -> ToshibaAcFcuState:
    """Gjør en forespørsel fra nettsiden om til én kommando til varmepumpen."""
    state = ToshibaAcFcuState()

    mode = device.ac_mode
    if "mode" in body:
        mode = _pick(ToshibaAcMode, body["mode"], device.supported.ac_mode, "modus")
        state.ac_mode = mode
    supported = device.supported.for_ac_mode(mode)

    if "power" in body:
        state.ac_status = _pick(ToshibaAcStatus, body["power"], supported.ac_status, "av/på")
    if "fan" in body:
        state.ac_fan_mode = _pick(ToshibaAcFanMode, body["fan"], supported.ac_fan_mode, "vifte")
    if "swing" in body:
        state.ac_swing_mode = _pick(ToshibaAcSwingMode, body["swing"], supported.ac_swing_mode, "luftretning")
    if "power_selection" in body:
        state.ac_power_selection = _pick(
            ToshibaAcPowerSelection, body["power_selection"], supported.ac_power_selection, "effekt"
        )
    if "merit_b" in body:
        state.ac_merit_b = _pick(ToshibaAcMeritB, body["merit_b"], supported.ac_merit_b, "peisfunksjon")

    merit_a = device.ac_merit_a
    if "merit_a" in body:
        merit_a = _pick(ToshibaAcMeritA, body["merit_a"], supported.ac_merit_a, "spesialmodus")
        state.ac_merit_a = merit_a

    was_8c = _in_8c(device.ac_mode, device.ac_merit_a)
    now_8c = _in_8c(mode, merit_a)
    lo, hi = TEMP_RANGE_8C if now_8c else TEMP_RANGE

    temperature = body.get("temperature")
    if temperature is None and was_8c != now_8c:
        # Inn i eller ut av 8 °C-modus: settpunktet må følge med, ellers blir det stående utenfor gyldig område.
        temperature = 8 if now_8c else 22
    if temperature is not None:
        if isinstance(temperature, bool) or not isinstance(temperature, int) or not lo <= temperature <= hi:
            raise HTTPException(400, f"Temperaturen må være et heltall mellom {lo} og {hi} °C")
        state.ac_temperature = temperature

    return state


# --------------------------------------------------------------------------
# Web
# --------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_: FastAPI) -> t.AsyncIterator[None]:
    if DEMO:
        log.info("Kjører i demomodus – ingen ekte varmepumpe styres")
    yield
    for account in list(accounts.values()):
        await account.stop()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _set_cookie(response: Response, request: Request, value: str) -> None:
    response.set_cookie(
        COOKIE,
        value,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
    )


@app.post("/api/login")
async def login(request: Request) -> Response:
    if throttle.locked():
        raise HTTPException(429, "For mange forsøk. Prøv igjen om noen minutter.")
    body = await request.json()
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    if not username or not password:
        raise HTTPException(400, "Skriv inn både brukernavn og passord.")
    if DEMO and password != "demo":
        throttle.fail()
        raise HTTPException(401, "Feil passord (i demomodus er passordet «demo»).")

    key = _account_key(username, password)
    if key in rejected:
        when, message = rejected[key]
        if time.time() - when < RETRY_WAIT:
            # Samme feil passord rett etterpå: ikke bruk opp et forsøk til hos Toshiba.
            raise HTTPException(401, message)
        del rejected[key]

    account = await get_account(username, password)
    if not account.connected:
        try:
            await asyncio.wait_for(asyncio.shield(account.start()), LOGIN_TIMEOUT)
        except asyncio.TimeoutError:
            raise HTTPException(504, "Toshiba svarte ikke i tide. Prøv igjen om litt.") from None
    if account.auth_failed:
        throttle.fail()
        message = account.error or "Feil brukernavn eller passord."
        await drop_account(account)
        raise HTTPException(401, message)
    if account.error and not account.devices:
        message = account.error
        await drop_account(account)
        raise HTTPException(502, message)

    throttle.ok()
    response = JSONResponse({"ok": True})
    _set_cookie(response, request, seal(username, password))
    return response


@app.post("/api/logout")
async def logout(request: Request) -> Response:
    creds = unseal(request.cookies.get(COOKIE))
    if creds:
        account = accounts.get(_account_key(*creds))
        if account:
            await drop_account(account)
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE)
    return response


@app.get("/api/state")
async def state(request: Request) -> dict[str, t.Any]:
    account = await require_account(request)
    return {
        "demo": DEMO,
        "error": account.error,
        "connecting": account.connecting,
        "can_retry": bool(account.error) and not account.connecting,
        "devices": [serialize(d) for d in account.devices.values()],
    }


@app.post("/api/reconnect")
async def reconnect(request: Request) -> dict[str, t.Any]:
    account = await require_account(request)
    if account.connected or account.connecting:
        return {"ok": True}
    wait = int(RETRY_WAIT - (time.time() - account.last_attempt))
    if wait > 0:
        raise HTTPException(429, f"Vent {wait} sekunder før du prøver igjen.")
    if account.manager:
        await account.stop()
    account.start()
    return {"ok": True}


def _device(account: Account, device_id: str) -> ToshibaAcDevice:
    device = account.devices.get(device_id)
    if not device:
        raise HTTPException(404, "Fant ikke varmepumpen")
    return device


@app.post("/api/devices/{device_id}")
async def command(device_id: str, request: Request) -> dict[str, t.Any]:
    device = _device(await require_account(request), device_id)
    body = await request.json()
    if not isinstance(body, dict) or not body:
        raise HTTPException(400, "Tom kommando")
    try:
        await device.send_state_to_ac(build_command(device, body))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("Kommando feilet")
        raise HTTPException(502, f"Fikk ikke sendt kommandoen til Toshiba: {e}") from e
    return {"ok": True}


@app.post("/api/devices/{device_id}/refresh")
async def refresh(device_id: str, request: Request) -> dict[str, t.Any]:
    device = _device(await require_account(request), device_id)
    if not DEMO:
        try:
            await device.state_reload()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"Fikk ikke hentet status fra Toshiba: {e}") from e
    return serialize(device)


@app.get("/healthz")
async def healthz() -> dict[str, bool]:
    return {"ok": True}


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/", StaticFiles(directory=STATIC), name="static")
