"""REST API: подключение, статус, джог, ноль, рамка, работа."""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .framing import FrameError, build_frame_gcode, frame_area_check, gcode_bounds
from .grbl import (
    FIRE_DEFAULT_DURATION_S,
    GrblConnection,
    GrblError,
    JobBusy,
    NotConnected,
    list_serial_ports,
)
from .jobs import JobManager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")

# Один порт — одно соединение: ATOMSTACK видит себя как единственный COM.
conn = GrblConnection()
jobs = JobManager(conn)


# ── модели запросов ──

class ConnectIn(BaseModel):
    port: str = Field(min_length=1)


class JogIn(BaseModel):
    axis: str
    distance: float = Field(gt=0, le=200)
    feed: float = Field(default=3000, gt=0, le=30000)


class FireIn(BaseModel):
    power_s: int = Field(default=100, ge=1, le=10000)
    duration_s: float = Field(default=FIRE_DEFAULT_DURATION_S, ge=0.2, le=10)


class FrameIn(BaseModel):
    gcode: str = ""
    bounds: Optional[Dict[str, float]] = None
    feed: float = Field(default=3000, gt=0, le=30000)
    power_s: int = Field(default=0, ge=0, le=10000)


class JobIn(BaseModel):
    gcode: str = Field(min_length=1)
    filename: str = ""


class CommandIn(BaseModel):
    command: str = Field(min_length=1, max_length=200)


# ── ошибки ──

def _http(exc: GrblError) -> HTTPException:
    if isinstance(exc, NotConnected):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, JobBusy):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


# ── вспомогательное ──

def _work_area() -> Optional[Dict[str, float]]:
    width = conn.settings_value("$130")
    height = conn.settings_value("$131")
    if width and height:
        return {"width": width, "height": height}
    return None


def _status_payload() -> Dict[str, Any]:
    st = conn.status()
    return {
        "connected": conn.connected,
        "port": conn.port,
        "baud": conn.baud,
        "firmware": conn.firmware,
        "state": st["state"] if st else None,
        "wpos": list(st["wpos"][:2]) if st else None,
        "mpos": list(st["mpos"][:2]) if st else None,
        "wco": list(st["wco"][:2]) if st else None,
        "feed": st["feed"] if st else 0,
        "work_area": _work_area(),
        "s_max": conn.settings_value("$30", 1000),
        "laser_mode": conn.settings_value("$32", 0) == 1,
        "job": jobs.current(),
    }


# ── порты и подключение ──

@router.get("/ports")
def get_ports() -> Dict[str, Any]:
    return {"ports": list_serial_ports()}


@router.post("/connect")
def post_connect(body: ConnectIn) -> Dict[str, Any]:
    try:
        info = conn.connect(body.port)
    except GrblError as exc:
        raise _http(exc) from exc
    logger.info("Подключено к %s @ %s", info["port"], info["baud"])
    return {"ok": True, **info}


@router.post("/disconnect")
def post_disconnect() -> Dict[str, Any]:
    if jobs.current() and jobs.current()["state"] in ("running", "paused"):
        raise HTTPException(status_code=409, detail="Сначала остановите работу")
    conn.disconnect()
    return {"ok": True}


@router.get("/status")
def get_status() -> Dict[str, Any]:
    return _status_payload()


@router.get("/console")
def get_console(count: int = 100) -> Dict[str, Any]:
    return {"lines": conn.console_tail(count)}


# ── движение ──

@router.post("/jog")
def post_jog(body: JogIn) -> Dict[str, Any]:
    try:
        conn.jog(body.axis.upper(), body.distance, body.feed)
    except GrblError as exc:
        raise _http(exc) from exc
    return {"ok": True}


@router.post("/jog/cancel")
def post_jog_cancel() -> Dict[str, Any]:
    conn.jog_cancel()
    return {"ok": True}


@router.post("/home")
def post_home() -> Dict[str, Any]:
    try:
        conn.home()
    except GrblError as exc:
        raise _http(exc) from exc
    return {"ok": True}


@router.post("/unlock")
def post_unlock() -> Dict[str, Any]:
    try:
        conn.unlock()
    except GrblError as exc:
        raise _http(exc) from exc
    return {"ok": True}


# ── ноль ──

@router.post("/origin/set")
def post_origin_set() -> Dict[str, Any]:
    try:
        result = conn.set_origin()
    except GrblError as exc:
        raise _http(exc) from exc
    return {"ok": True, **result}


@router.post("/origin/goto")
def post_origin_goto() -> Dict[str, Any]:
    try:
        conn.goto_origin()
    except GrblError as exc:
        raise _http(exc) from exc
    return {"ok": True}


# ── тестовый выстрел ──

@router.post("/fire")
def post_fire(body: FireIn) -> Dict[str, Any]:
    try:
        result = conn.fire(body.power_s, body.duration_s)
    except GrblError as exc:
        raise _http(exc) from exc
    return {"ok": True, **result}


@router.post("/fire/stop")
def post_fire_stop() -> Dict[str, Any]:
    conn.fire_stop()
    return {"ok": True}


# ── рамка ──

@router.post("/frame")
def post_frame(body: FrameIn) -> Dict[str, Any]:
    try:
        bounds = body.bounds or gcode_bounds(body.gcode)
        if not bounds:
            raise FrameError("Нет габарита: задайте G-code или bounds")
        check = frame_area_check(bounds, _work_area())
        if check["blocked"]:
            raise FrameError("; ".join(check["warnings"]) or "Работа вне зоны")
        lines = build_frame_gcode(bounds, feed=body.feed, power_s=body.power_s)
        snapshot = jobs.start("\n".join(lines), filename="Рамка")
    except (GrblError, FrameError) as exc:
        raise _http(exc) from exc
    return {"ok": True, "bounds": bounds, "warnings": check["warnings"], "job": snapshot}


@router.post("/bounds")
def post_bounds(body: JobIn) -> Dict[str, Any]:
    """Габарит G-code без запуска — для предпросмотра и рамки."""
    bounds = gcode_bounds(body.gcode)
    return {"bounds": bounds, "warnings": frame_area_check(bounds, _work_area())["warnings"] if bounds else []}


# ── работа ──

@router.post("/job/start")
def post_job_start(body: JobIn) -> Dict[str, Any]:
    bounds = gcode_bounds(body.gcode)
    if bounds:
        check = frame_area_check(bounds, _work_area())
        if check["blocked"]:
            raise HTTPException(status_code=400, detail="; ".join(check["warnings"]))
    try:
        snapshot = jobs.start(body.gcode, filename=body.filename)
    except GrblError as exc:
        raise _http(exc) from exc
    return {"ok": True, "job": snapshot, "warnings": check["warnings"] if bounds else []}


@router.post("/job/pause")
def post_job_pause() -> Dict[str, Any]:
    try:
        return {"ok": True, "job": jobs.pause()}
    except GrblError as exc:
        raise _http(exc) from exc


@router.post("/job/resume")
def post_job_resume() -> Dict[str, Any]:
    try:
        return {"ok": True, "job": jobs.resume()}
    except GrblError as exc:
        raise _http(exc) from exc


@router.post("/job/cancel")
def post_job_cancel() -> Dict[str, Any]:
    try:
        return {"ok": True, "job": jobs.cancel()}
    except GrblError as exc:
        raise _http(exc) from exc


# ── консоль ──

@router.post("/command")
def post_command(body: CommandIn) -> Dict[str, Any]:
    try:
        conn.send_command(body.command.strip(), timeout=15.0)
    except GrblError as exc:
        raise _http(exc) from exc
    return {"ok": True}
