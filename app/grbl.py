"""Транспорт GRBL по USB-serial: подключение, статус, команды, джог, огонь.

Протокол GRBL 1.1 (github.com/gnea/grbl):

- realtime-байты без перевода строки: b'?' — статус, b'!' — feed hold,
  b'~' — resume, b'\\x18' — мягкий сброс, b'\\x85' — отмена джога;
- статус приходит строкой вида ``<Idle|MPos:x,y,z|WCO:x,y,z|FS:f,s>``,
  рабочие координаты WPos = MPos - WCO;
- обычные команды подтверждаются ``ok`` (или ``error:N``); буфер приёмника
  платы 128 байт, поэтому при стриминге работы держим в полёте не больше
  RX_BUFFER байт — иначе планнер движения пустеет и рез идёт рывками;
- ноль реза ставится командой ``G10 L2 P1 X.. Y..``: она пишет смещение
  рабочей системы G54 в EEPROM платы — переживает отключение питания
  (в отличие от G92, который живёт до сброса).

Открытие USB-serial (CH340/CP210x) дёргает DTR и сбрасывает плату —
поэтому после открытия выжидаем время на загрузку и не шлём команды
раньше, чем плата ответила на первый '?'.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

STATUS_RE = re.compile(r"<(?P<state>\w+)(?::\d+)?\|(?P<fields>[^>]*)>")
BANNER_RE = re.compile(r"Grbl\s+(?P<ver>[\d.]+)", re.IGNORECASE)

# Типичные USB-serial чипы контрочек лазеров/CNC.
KNOWN_CHIPS = {
    (0x1A86, 0x7523): "CH340",
    (0x1A86, 0x5523): "CH340K",
    (0x10C4, 0xEA60): "CP210x",
    (0x303A, None): "ESP32",
}

# Запас под 128-байтный буфер приёмника GRBL.
RX_BUFFER = 120

# Попытки скорости подключения: Atomstack и большинство GRBL-контроллеров
# живут на 115200, но встречаются и 57600.
BAUD_CANDIDATES = (115200, 57600)

# Параметры тестового выстрела: 0.3 мм при F12 = 1.5 с лазера в движении.
FIRE_DISTANCE_MM = 0.3
FIRE_FEED_MM_MIN = 12.0
FIRE_DEFAULT_DURATION_S = 1.5
FIRE_STOP_GAP_S = 0.25


class GrblError(RuntimeError):
    """Ошибка обмена с платой; текст показывается пользователю как есть."""


class NotConnected(GrblError):
    pass


class JobBusy(GrblError):
    pass


def list_serial_ports() -> List[Dict[str, Any]]:
    """Порты USB-serial с пометкой известных чипов контрочек."""
    from serial.tools import list_ports

    result = []
    for port in list_ports.comports():
        chip = None
        for (vid, pid), name in KNOWN_CHIPS.items():
            if port.vid == vid and (pid is None or port.pid == pid):
                chip = name
                break
        result.append({
            "device": port.device,
            "description": port.description or "",
            "chip": chip,
        })
    return result


def parse_status(line: str) -> Optional[Dict[str, Any]]:
    """Разбор строки статуса GRBL; None если это не статус."""
    match = STATUS_RE.search(line)
    if not match:
        return None

    fields: Dict[str, str] = {}
    for segment in match.group("fields").split("|"):
        key, _, value = segment.partition(":")
        if key:
            fields[key] = value

    def xyz(key: str) -> Optional[Tuple[float, float, float]]:
        parts = fields.get(key, "").split(",")
        if len(parts) < 3:
            return None
        try:
            return (float(parts[0]), float(parts[1]), float(parts[2]))
        except ValueError:
            return None

    mpos = xyz("MPos")
    if mpos is None:
        return None
    wco = xyz("WCO") or (0.0, 0.0, 0.0)
    wpos = tuple(m - w for m, w in zip(mpos, wco))

    feed = speed = 0.0
    fs = fields.get("FS", "").split(",")
    try:
        if fs and fs[0]:
            feed = float(fs[0])
        if len(fs) > 1 and fs[1]:
            speed = float(fs[1])
    except ValueError:
        pass

    return {
        "state": match.group("state"),
        "mpos": mpos,
        "wpos": wpos,
        "wco": wco,
        "feed": feed,
        "speed": speed,
    }


class GrblConnection:
    """Одно соединение с одной платой: reader-поток + очередь ответов.

    Ручные команды идут через send_command (ждут ok под замком), а работа —
    своим потоком со стримингом; во время работы ручные команды блокируются
    флагом job_busy, realtime-байты (! ~ 0x18 ?) проходят всегда.
    """

    def __init__(self) -> None:
        self._ser = None
        self._reader: Optional[threading.Thread] = None
        self._poller: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._responses: "queue.Queue[str]" = queue.Queue()
        self._cmd_lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._status: Optional[Dict[str, Any]] = None
        self._status_ts: float = 0.0
        self._link_alive = False
        self._job_busy = False
        self._console: List[Dict[str, Any]] = []
        self._console_lock = threading.Lock()
        self.port: Optional[str] = None
        self.baud: Optional[int] = None
        self.firmware: Optional[str] = None
        self.settings: Dict[str, str] = {}
        self._fire_active = False

    # ── подключение ──

    @property
    def connected(self) -> bool:
        return self._link_alive and self._ser is not None

    @property
    def job_busy(self) -> bool:
        return self._job_busy

    @property
    def fire_active(self) -> bool:
        return self._fire_active

    def set_job_busy(self, busy: bool) -> None:
        self._job_busy = busy

    def connect(self, port: str) -> Dict[str, Any]:
        """Открывает порт, ловит баннер и читает $$; пробует обе скорости."""
        self.disconnect()
        last_error = "нет ответа платы"
        for baud in BAUD_CANDIDATES:
            try:
                self._open(port, baud)
                if self._handshake():
                    self.settings = self._read_settings()
                    banner = self.firmware or ""
                    return {"port": port, "baud": baud, "firmware": banner,
                            "settings": dict(self.settings)}
                last_error = "плата не отвечает на статус GRBL"
            except GrblError as exc:
                last_error = str(exc)
            self.disconnect()
        raise GrblError(f"Не удалось подключиться к {port}: {last_error}")

    def _open(self, port: str, baud: int) -> None:
        import serial

        try:
            self._ser = serial.Serial(port, baud, timeout=0.2, write_timeout=3)
        except Exception as exc:  # порт занят, нет, не тот драйвер
            raise GrblError(f"Не открыть {port}: {exc}") from exc
        self.port = port
        self.baud = baud
        self._stop.clear()
        self._link_alive = True
        with self._console_lock:
            self._console.clear()
        # CH340 дёргает DTR при открытии и сбрасывает плату — ждём загрузки.
        time.sleep(2.0)
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name=f"grbl-reader-{port}")
        self._reader.start()
        self._poller = threading.Thread(target=self._poll_loop, daemon=True,
                                        name=f"grbl-poller-{port}")
        self._poller.start()

    def _handshake(self) -> bool:
        """Плата ответила на '?' — значит это живой GRBL."""
        return self.wait_status(timeout=3.0)

    def _read_loop(self) -> None:
        ser = self._ser
        while not self._stop.is_set() and ser is not None:
            try:
                raw = ser.readline()
            except Exception as exc:
                if not self._stop.is_set():
                    logger.warning("Порт потерян: %s", exc)
                    self._link_alive = False
                break
            if not raw:
                continue
            text = raw.decode("utf-8", errors="ignore").strip()
            if not text:
                continue
            banner = BANNER_RE.search(text)
            if banner and not self.firmware:
                self.firmware = f"Grbl {banner.group('ver')}"
            status = parse_status(text)
            if status:
                with self._status_lock:
                    self._status = status
                    self._status_ts = time.monotonic()
                continue  # телеметрию в консоль не дублируем
            # Всё, что не статус, кладём в очередь ответов: ok/error ждут
            # команды, строки $N=V — сборщик настроек; лишнее потребители
            # (send_command, стример работы) просто пропускают.
            self._responses.put(text)
            self._push_console(text)

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            self.send_realtime("?")
            time.sleep(0.5)

    def disconnect(self) -> None:
        self._stop.set()
        self._link_alive = False
        ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
        for thread in (self._reader, self._poller):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=1.0)
        self._reader = self._poller = None
        with self._status_lock:
            self._status = None
        self.settings = {}
        self.firmware = None
        self.port = None

    # ── приём/передача ──

    def _write(self, payload: bytes) -> None:
        ser = self._ser
        if ser is None or not self._link_alive:
            raise NotConnected("Лазер не подключён")
        try:
            with self._tx_lock:
                ser.write(payload)
        except Exception as exc:
            self._link_alive = False
            raise GrblError(f"Ошибка записи в порт: {exc}") from exc

    def stream_line(self, line: str) -> None:
        """Строка в буфер платы без ожидания ok — путь стримера работы."""
        self._write(line.encode("utf-8") + b"\n")

    def next_response(self, timeout: float = 0.5) -> Optional[str]:
        """Следующая строка из очереди ответов (ok/error/прочее) или None."""
        try:
            return self._responses.get(timeout=timeout)
        except queue.Empty:
            return None

    def send_realtime(self, char: str) -> None:
        """Realtime-байт: без перевода строки и без ожидания ok."""
        try:
            self._write(char.encode("latin-1"))
        except GrblError:
            pass  # опрос статуса не должен ронять поток из-за мгновенной потери порта

    def _drain_responses(self) -> None:
        while True:
            try:
                self._responses.get_nowait()
            except queue.Empty:
                return

    def send_command(self, command: str, timeout: float = 10.0) -> None:
        """Строка G-code/$$ в очередь и ожидание ok (под замком)."""
        if self._job_busy:
            raise JobBusy("Идёт работа — дождитесь её конца или отмените")
        if not self.connected:
            raise NotConnected("Лазер не подключён")
        with self._cmd_lock:
            self._drain_responses()
            self._push_console(f"→ {command}", kind="command")
            self._write(command.encode("utf-8") + b"\n")
            self._await_ok(timeout)

    def _await_ok(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(deadline - time.monotonic(), 0.1)
            try:
                text = self._responses.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            lowered = text.lower()
            if lowered == "ok":
                return
            if lowered.startswith(("error", "alarm")):
                raise GrblError(f"Плата отклонила команду: {text}")
        raise GrblError("Плата не ответила вовремя (timeout)")

    def wait_status(self, timeout: float = 3.0) -> bool:
        """Шлёт '?' и ждёт свежую строку статуса."""
        if not self.connected:
            return False
        with self._status_lock:
            before = self._status_ts
        self.send_realtime("?")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._status_lock:
                if self._status_ts > before and self._status is not None:
                    return True
            time.sleep(0.05)
        return False

    def status(self) -> Optional[Dict[str, Any]]:
        with self._status_lock:
            if self._status is None:
                return None
            return dict(self._status)

    def _read_settings(self) -> Dict[str, str]:
        """$$ → карта настроек: {'30': '1000', '130': '320', ...}.

        Плата печатает строки $N=V и завершает всё ok; не-ок строки сюда
        попадают из той же очереди ответов, что и подтверждения команд.
        """
        if not self.connected:
            raise NotConnected("Лазер не подключён")
        with self._cmd_lock:
            self._drain_responses()
            self._push_console("→ $$", kind="command")
            self._write(b"$$\n")
            collected: Dict[str, str] = {}
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                try:
                    text = self._responses.get(timeout=0.5)
                except queue.Empty:
                    continue
                lowered = text.lower()
                if lowered == "ok":
                    return collected
                if lowered.startswith(("error", "alarm")):
                    raise GrblError(f"Плата отклонила $$: {text}")
                match = re.match(r"\$(\d+)=(.+)", text.strip())
                if match:
                    collected[match.group(1)] = match.group(2).strip()
            raise GrblError("Плата не ответила на $$ (timeout)")

    # ── консоль ──

    def _push_console(self, text: str, kind: str = "line") -> None:
        with self._console_lock:
            self._console.append({"message": text, "kind": kind,
                                  "time": time.time()})
            if len(self._console) > 300:
                del self._console[:-300]

    def console_tail(self, count: int = 100) -> List[Dict[str, Any]]:
        with self._console_lock:
            return list(self._console[-count:])

    # ── операции ──

    def jog(self, axis: str, distance: float, feed: float) -> None:
        if axis not in ("X", "Y"):
            raise GrblError("Джог только по X/Y")
        self.send_command(f"$J=G91 G21 {axis}{distance:.3f} F{feed:.0f}")

    def jog_cancel(self) -> None:
        self.send_realtime("\x85")

    def home(self) -> None:
        self.send_command("$H", timeout=90.0)

    def unlock(self) -> None:
        """Снять Alarm ($X) — разблокировка после сбоя по концевикам."""
        self.send_command("$X")

    def current_wpos(self) -> Optional[Tuple[float, float]]:
        st = self.status()
        if st is None:
            return None
        return (st["wpos"][0], st["wpos"][1])

    def set_origin(self) -> Dict[str, float]:
        """Текущая позиция головы становится началом координат (0,0).

        G10 L2 P1 X.. Y.. записывает в EEPROM G54 со смещением, равным
        текущим машинным координатам — после этого голова в этой точке
        показывает WPos 0,0, а файлы режутся отсюда.
        """
        if not self.wait_status(timeout=2.0):
            raise GrblError("Нет статуса от платы")
        st = self.status()
        if st is None:
            raise GrblError("Нет статуса от платы")
        mx, my = st["mpos"][0], st["mpos"][1]
        self.send_command(f"G10 L2 P1 X{mx:.3f} Y{my:.3f}")
        return {"machine_x": mx, "machine_y": my}

    def goto_origin(self) -> None:
        """Поехать в рабочий ноль (0,0) текущей системы координат."""
        self.send_command("G90")
        self.send_command("G0 X0 Y0")

    def fire(self, power_s: int, duration_s: float = FIRE_DEFAULT_DURATION_S) -> Dict[str, float]:
        """Тестовый выстрел: короткое движение с M3 — в лазерном режиме
        GRBL ($32=1) M3 без движения не излучает, поэтому стреляем только
        во время G1. Через duration_s плата глушится автоматически."""
        if self._job_busy:
            raise JobBusy("Идёт работа — тестовый выстрел недоступен")
        lines = [
            "G91",
            f"G1 X{FIRE_DISTANCE_MM:g} F{FIRE_FEED_MM_MIN:g} S{int(power_s)} M3",
            "G90",
        ]
        self._fire_active = True
        try:
            for line in lines:
                self.send_command(line, timeout=5.0)
        except GrblError:
            self._fire_active = False
            raise
        timer = threading.Timer(duration_s, self._stop_fire)
        timer.daemon = True
        timer.start()
        return {"duration_s": duration_s, "power_s": power_s}

    def _stop_fire(self) -> None:
        # Feed hold в лазерном режиме гасит луч, сброс выбрасывает
        # остаток движения из планировщика.
        try:
            self.send_realtime("!")
            time.sleep(FIRE_STOP_GAP_S)
            self.send_realtime("\x18")
        finally:
            self._fire_active = False

    def fire_stop(self) -> None:
        self._stop_fire()

    def settings_value(self, key: str, default: Optional[float] = None) -> Optional[float]:
        raw = self.settings.get(key)
        if raw is None:
            return default
        try:
            return float(raw)
        except ValueError:
            return default
