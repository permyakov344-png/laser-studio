"""Рамка (framing): облёт прямоугольника лазером и проверка рабочей зоны.

Рамка нужна, чтобы до реза увидеть, ляжет ли макет на материал: голова
обводит габарит работы по периметру. Лазер при этом выключен по умолчанию
(только M5), но можно задать явную мощность — тогда по контуру идёт слабый
след, видный на материале.

Координаты габарита приходят в рабочей системе координат (от установленного
нуля), поэтому облёт автоматически учитывает смещение G54 — отдельные
вычисления макет + ноль не нужны.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


class FrameError(ValueError):
    """Габарит задан неверно или не влезает в рабочую зону."""


def _validate_bounds(bounds: Dict[str, float]) -> tuple:
    try:
        x0 = float(bounds["min_x"])
        y0 = float(bounds["min_y"])
        x1 = float(bounds["max_x"])
        y1 = float(bounds["max_y"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FrameError("Габарит должен содержать min_x, min_y, max_x, max_y") from exc
    if x1 <= x0 or y1 <= y0:
        raise FrameError("Пустой габарит: max должен быть больше min")
    return x0, y0, x1, y1


def frame_area_check(
    bounds: Dict[str, float],
    work_area: Optional[Dict[str, float]],
    margin_mm: float = 1.0,
) -> Dict[str, Any]:
    """Проверка габарита против рабочей зоны $130/$131.

    blocked  — габарит шире зоны, резать нельзя;
    warnings — часть макета выходит за зону (область, куда лазер не доедет).
    """
    x0, y0, x1, y1 = _validate_bounds(bounds)
    result: Dict[str, Any] = {"blocked": False, "warnings": []}
    if not work_area:
        result["warnings"].append("Рабочая зона неизвестна ($130/$131 не прочитаны)")
        return result

    width = float(work_area.get("width", 0) or 0)
    height = float(work_area.get("height", 0) or 0)
    if width <= 0 or height <= 0:
        result["warnings"].append("Рабочая зона неизвестна ($130/$131 не прочитаны)")
        return result

    bw, bh = x1 - x0, y1 - y0
    if bw > width + margin_mm or bh > height + margin_mm:
        result["blocked"] = True
        result["warnings"].append(
            f"Габарит {bw:.1f}×{bh:.1f} мм шире зоны {width:.0f}×{height:.0f} мм"
        )
        return result

    # Работа в рабочих координатах: зона — это 0..width, 0..height от нуля.
    if x0 < -margin_mm or y0 < -margin_mm:
        result["warnings"].append(
            "Начало макета левее/ниже нуля — эта часть не будет вырезана"
        )
    if x1 > width + margin_mm or y1 > height + margin_mm:
        result["warnings"].append(
            "Правый/верхний край макета за пределами зоны — обрезается"
        )
    return result


def build_frame_gcode(
    bounds: Dict[str, float],
    feed: float = 3000.0,
    power_s: int = 0,
) -> list:
    """G-code облёта прямоугольника по периметру.

    power_s=0 → лазер гарантированно погашен (M5 на всём пути);
    иначе M3 S<power> включает слабый след для видимости на материале.
    """
    x0, y0, x1, y1 = _validate_bounds(bounds)
    feed = max(100.0, float(feed))
    lines = [
        "G21",          # миллиметры
        "G90",          # абсолютные координаты
        "M5",           # лазер выключен на подъёме к точке старта
        f"G0 F{feed:.0f} X{x0:.3f} Y{y0:.3f}",
    ]
    if power_s > 0:
        lines.append(f"M3 S{int(power_s)}")
    lines += [
        f"G1 F{feed:.0f} X{x1:.3f} Y{y0:.3f}",
        f"G1 X{x1:.3f} Y{y1:.3f}",
        f"G1 X{x0:.3f} Y{y1:.3f}",
        f"G1 X{x0:.3f} Y{y0:.3f}",
        "M5",           # луч гасит в любом случае
    ]
    return lines


def gcode_bounds(gcode_text: str) -> Optional[Dict[str, float]]:
    """Габарит по G-code: только режущие движения G1/G2/G3 (как в NOPAL).

    G0 не считаем: это быстрый подъезд без излучения, по нему не судят,
    где нужен материал. Гарку G2/G3 приближаем конечной точкой — для
    лазерных макетов (по сути ломаные) погрешность несущественна.
    """
    import re

    x = y = 0.0
    abs_mode = True
    unit = 1.0
    motion = None  # текущий модальный режим: 'G0','G1','G2','G3'
    min_x = min_y = max_x = max_y = None

    word_re = re.compile(r"([A-Za-z])\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)")

    for raw in gcode_text.splitlines():
        line = raw.split(";")[0]
        line = re.sub(r"\([^)]*\)", "", line)
        if not line.strip():
            continue
        nx, ny = x, y
        for letter, value in word_re.findall(line):
            letter = letter.upper()
            num = float(value)
            if letter == "G":
                code = int(num)
                if code in (0, 1, 2, 3):
                    motion = f"G{code}"
                elif code == 90:
                    abs_mode = True
                elif code == 91:
                    abs_mode = False
                elif code == 20:
                    unit = 25.4
                elif code == 21:
                    unit = 1.0
            elif letter == "X":
                nx = num * unit if abs_mode else x + num * unit
            elif letter == "Y":
                ny = num * unit if abs_mode else y + num * unit

        if nx != x or ny != y:
            if motion in ("G1", "G2", "G3"):
                for px, py in ((x, y), (nx, ny)):
                    min_x = px if min_x is None else min(min_x, px)
                    max_x = px if max_x is None else max(max_x, px)
                    min_y = py if min_y is None else min(min_y, py)
                    max_y = py if max_y is None else max(max_y, py)
            x, y = nx, ny

    if min_x is None:
        return None
    return {"min_x": min_x, "min_y": min_y, "max_x": max_x, "max_y": max_y}
