"""Работа (job): стриминг G-code в плату с подсчётом символов.

GRBL держит в приёмнике 128 байт. Если залить больше — плата просто
бросает лишнее, и рез превращается в рывки с пропущенными участками.
Поэтому шлём строки по одной и следим, чтобы сумма неподтверждённых
байт не превышала безопасный запас: каждое 'ok' освобождает ровно
столько байт, сколько занимала подтверждённая строка (символ перевода
строки входит в подсчёт — так считает сам GRBL).

Пауза — realtime '!' (плата останавливает движение, буфер остаётся),
продолжение — '~'. Отмена — 0x18 (мягкий сброс: планировщик пустеет,
G54 и настройки в EEPROM остаются на месте).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

from .grbl import RX_BUFFER, GrblConnection, GrblError, JobBusy, NotConnected

logger = logging.getLogger(__name__)

# Сколько ждать 'ok' от одной строки, прежде чем считать связь потерянной.
RESPONSE_TIMEOUT_S = 20.0

# Пропускаем пустые строки и комментарии: они едят буфер без толку.
def _prepare_lines(gcode_text: str) -> List[str]:
    lines = []
    for raw in gcode_text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        lines.append(line)
    return lines


class Job:
    """Одна работа: состояние, прогресс и поток стримера."""

    def __init__(self, conn: GrblConnection, gcode_text: str, filename: str = "") -> None:
        self.conn = conn
        self.filename = filename
        self.lines = _prepare_lines(gcode_text)
        if not self.lines:
            raise GrblError("В G-code нет ни одной команды")
        self.state = "running"  # running | paused | completed | error | cancelled
        self.error: Optional[str] = None
        self.current = 0         # подтверждено строк
        self.total = len(self.lines)
        self.started_at = time.time()
        self.finished_at: Optional[float] = None
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="laser-job")

    # ── управление ──

    def start(self) -> None:
        self.conn.set_job_busy(True)
        self._thread.start()

    def pause(self) -> None:
        if self.state != "running":
            return
        self._pause.set()
        self.state = "paused"
        self.conn.send_realtime("!")

    def resume(self) -> None:
        if self.state != "paused":
            return
        self._pause.clear()
        self.state = "running"
        self.conn.send_realtime("~")

    def cancel(self) -> None:
        if self.state in ("completed", "error", "cancelled"):
            return
        self._cancel.set()
        self._pause.clear()
        # 0x18: сброс планировщика и приёмника, позиция и G54 сохраняются.
        self.conn.send_realtime("\x18")

    def snapshot(self) -> Dict[str, Any]:
        progress = (self.current / self.total * 100.0) if self.total else 0.0
        elapsed = (self.finished_at or time.time()) - self.started_at
        return {
            "filename": self.filename,
            "state": self.state,
            "current": self.current,
            "total": self.total,
            "progress": round(progress, 1),
            "error": self.error,
            "elapsed_s": round(elapsed, 1),
        }

    # ── поток ──

    def _run(self) -> None:
        pending: List[int] = []   # байты каждой неподтверждённой строки
        used = 0
        idx = 0
        self._no_response_since: Optional[float] = None
        try:
            while idx < self.total or pending:
                if self._cancel.is_set():
                    self.state = "cancelled"
                    return
                if self._pause.is_set():
                    time.sleep(0.2)
                    continue

                # Заливаем столько, сколько влезает в буфер платы.
                while idx < self.total and not self._cancel.is_set():
                    if self._pause.is_set():
                        break
                    line = self.lines[idx]
                    need = len(line) + 1  # +1 за \n — так считает GRBL
                    if pending and used + need > RX_BUFFER:
                        break
                    self.conn.stream_line(line)
                    pending.append(need)
                    used += need
                    idx += 1

                if not pending:
                    break

                text = self.conn.next_response(timeout=0.5)
                if text is None:
                    if self._no_response_since and time.time() - self._no_response_since > RESPONSE_TIMEOUT_S:
                        raise GrblError(
                            f"Плата не отвечает дольше {RESPONSE_TIMEOUT_S:.0f} с "
                            f"(строка {self.current + 1} из {self.total})"
                        )
                    if self._no_response_since is None:
                        self._no_response_since = time.time()
                    continue
                self._no_response_since = None

                lowered = text.lower()
                if lowered == "ok":
                    used -= pending.pop(0)
                    self.current += 1
                elif lowered.startswith(("error", "alarm")):
                    raise GrblError(f"Строка {self.current + 1}: {text}")

            if self._cancel.is_set():
                self.state = "cancelled"
            else:
                self.state = "completed"
        except GrblError as exc:
            logger.warning("Работа прервана: %s", exc)
            self.error = str(exc)
            self.state = "error"
            # Сброс, чтобы плата не продолжала выполнять остаток буфера.
            self.conn.send_realtime("\x18")
        except Exception as exc:  # noqa: BLE001 — любая ошибка должна убить работу, а не поток
            logger.exception("Непредвиденная ошибка работы")
            self.error = f"Внутренняя ошибка: {exc}"
            self.state = "error"
            self.conn.send_realtime("\x18")
        finally:
            self.finished_at = time.time()
            self.conn.set_job_busy(False)


class JobManager:
    """Единственная работа за раз; ручные команды во время неё блокируются."""

    def __init__(self, conn: GrblConnection) -> None:
        self._conn = conn
        self._job: Optional[Job] = None
        self._lock = threading.Lock()

    def start(self, gcode_text: str, filename: str = "") -> Dict[str, Any]:
        if not self._conn.connected:
            raise NotConnected("Лазер не подключён")
        with self._lock:
            if self._job is not None and self._job.state in ("running", "paused"):
                raise JobBusy("Другая работа уже идёт — дождитесь её конца")
            job = Job(self._conn, gcode_text, filename)
            self._job = job
            job.start()
            return job.snapshot()

    def current(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._job is None:
                return None
            return self._job.snapshot()

    def _get_active(self) -> Job:
        with self._lock:
            job = self._job
        if job is None or job.state not in ("running", "paused"):
            raise GrblError("Сейчас ничего не режется")
        return job

    def pause(self) -> Dict[str, Any]:
        self._get_active().pause()
        return self.current()  # type: ignore[return-value]

    def resume(self) -> Dict[str, Any]:
        self._get_active().resume()
        return self.current()  # type: ignore[return-value]

    def cancel(self) -> Dict[str, Any]:
        self._get_active().cancel()
        return self.current()  # type: ignore[return-value]
