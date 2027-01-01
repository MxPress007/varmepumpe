"""Varmepumpe – liten webapp for å styre Toshiba varmepumper over internett.

Snakker med Toshibas skytjeneste (samme som appen «Toshiba Home AC Control»)
via biblioteket toshiba-ac. Konfigureres med miljøvariabler, se README.md.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import time
import typing as t
from contextlib import asynccontextmanager
from pathlib import Path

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

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("varmepumpe")

STATIC = Path(__file__).parent / "static"

DEMO = os.environ.get("DEMO", "") == "1"
TOSHIBA_USER = os.environ.get("TOSHIBA_USER", "")
TOSHIBA_PASS = os.environ.get("TOSHIBA_PASS", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
# Uten SESSION_SECRET utledes nøkkelen fra passordene, så innloggingen overlever omstart
# og alle logges ut når et passord byttes.
SESSION_SECRET = (
    os.environ.get("SESSION_SECRET", "").encode()
    or hashlib.sha256(f"vp-session\0{APP_PASSWORD}\0{TOSHIBA_PASS}".encode()).digest()
    if APP_PASSWORD
    else secrets.token_bytes(32)
)

COOKIE = "vp_session"
SESSION_DAYS = 90
TEMP_RANGE = (17, 30)
TEMP_RANGE_8C = (5, 13)


# --------------------------------------------------------------------------
# Innlogging
# --------------------------------------------------------------------------


def _sign(expires: int) -> str:
    return hmac.new(SESSION_SECRET, str(expires).encode(), hashlib.sha256).hexdigest()


def make_session() -> str:
    expires = int(time.time()) + SESSION_DAYS * 86400
    return f"{expires}.{_sign(expires)}"


def valid_session(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    expires_s, sig = token.split(".", 1)
    if not expires_s.isdigit() or int(expires_s) < time.time():
        return False
    return hmac.compare_digest(sig, _sign(int(expires_s)))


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


def require_login(request: Request) -> None:
    if not valid_session(request.cookies.get(COOKIE)):
        raise HTTPException(401, "Ikke innlogget")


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


class Hub:
    def __init__(self) -> None:
        self.manager: ToshibaAcDeviceManager | None = None
        self.devices: dict[str, ToshibaAcDevice] = {}
        self.error: str | None = None
        self.connecting = False
        self.task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if DEMO:
            device = _demo_device()
            self.devices = {device.ac_unique_id: device}
            log.info("Kjører i demomodus – ingen ekte varmepumpe styres")
            return
        if not (TOSHIBA_USER and TOSHIBA_PASS):
            self.error = "TOSHIBA_USER og TOSHIBA_PASS er ikke satt på serveren."
            log.error(self.error)
            return
        self.connecting = True
        self.task = asyncio.create_task(self._connect_loop())

    async def _connect_loop(self) -> None:
        delay = 60
        while True:
            try:
                self.manager = ToshibaAcDeviceManager(TOSHIBA_USER, TOSHIBA_PASS)
                await self.manager.connect()
                devices = await self.manager.get_devices()
                self.devices = {d.ac_unique_id: d for d in devices}
                self.error = None if devices else "Fant ingen varmepumper på Toshiba-kontoen."
                self.connecting = False
                log.info("Koblet til Toshiba, %d enhet(er)", len(devices))
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 – vi vil prøve igjen uansett feil
                self.error = f"Får ikke kontakt med Toshiba: {type(e).__name__}: {e}"
                log.error(self.error)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1800)

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
        if self.manager:
            try:
                await self.manager.shutdown()
            except Exception:  # noqa: BLE001
                log.exception("Feil under nedkobling")


hub = Hub()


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
    if not DEMO and not APP_PASSWORD:
        log.error("APP_PASSWORD er ikke satt – ingen kan logge inn før den er lagt inn.")
    await hub.start()
    yield
    await hub.stop()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.post("/api/login")
async def login(request: Request) -> Response:
    if throttle.locked():
        raise HTTPException(429, "For mange forsøk. Prøv igjen om noen minutter.")
    if not DEMO and not APP_PASSWORD:
        raise HTTPException(503, "Appen er ikke satt opp ennå: APP_PASSWORD mangler på serveren.")
    body = await request.json()
    password = str(body.get("password", ""))
    expected = APP_PASSWORD if APP_PASSWORD else "demo"
    if not hmac.compare_digest(password.encode(), expected.encode()):
        throttle.fail()
        await asyncio.sleep(1)
        raise HTTPException(401, "Feil passord")
    throttle.ok()
    response = JSONResponse({"ok": True})
    response.set_cookie(
        COOKIE,
        make_session(),
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
    )
    return response


@app.post("/api/logout")
async def logout() -> Response:
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE)
    return response


@app.get("/api/state")
async def state(request: Request) -> dict[str, t.Any]:
    require_login(request)
    return {
        "demo": DEMO,
        "error": hub.error,
        "connecting": hub.connecting,
        "devices": [serialize(d) for d in hub.devices.values()],
    }


@app.post("/api/devices/{device_id}")
async def command(device_id: str, request: Request) -> dict[str, t.Any]:
    require_login(request)
    device = hub.devices.get(device_id)
    if not device:
        raise HTTPException(404, "Fant ikke varmepumpen")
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
    require_login(request)
    device = hub.devices.get(device_id)
    if not device:
        raise HTTPException(404, "Fant ikke varmepumpen")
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
