"""Render recorded telemetry to PNG without a GUI or blocking the bot loop."""
from __future__ import annotations

import math
from datetime import datetime, timezone, tzinfo
from io import BytesIO
from threading import Lock

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.figure import Figure

PERIODS = {"day": (1, "24 години"), "week": (7, "7 днів"), "month": (30, "30 днів")}
_render_lock = Lock()


def chart_series(rows: list[tuple], column: int, gap_seconds: int) -> tuple[list, list]:
    """NaNs break lines at missing readings and long measurement gaps."""
    timestamps, values = [], []
    previous = None
    for row in rows:
        ts = row[0]
        if previous is not None and ts - previous > gap_seconds:
            timestamps.append(datetime.fromtimestamp(previous + 1, tz=timezone.utc))
            values.append(math.nan)
        timestamps.append(datetime.fromtimestamp(ts, tz=timezone.utc))
        value = row[column]
        values.append(float(value) if value is not None and math.isfinite(value) else math.nan)
        previous = ts
    return timestamps, values


def render_chart(
    rows: list[tuple], start: datetime, end: datetime, zone: tzinfo,
    period: str, *, gap_seconds: int = 900,
) -> BytesIO:
    with _render_lock:
        extended = bool(rows and len(rows[0]) >= 6)
        figure = Figure(figsize=(11, 11 if extended else 7), dpi=140, facecolor="#f4f7fb")
        FigureCanvasAgg(figure)
        axes = figure.subplots(4 if extended else 2, 1, sharex=True)
        battery, load = axes[:2]
        specs = [(battery, 1, "Заряд батареї, %", "#2563eb"),
                 (load, 2, "Навантаження, Вт", "#cf7500")]
        if extended:
            specs.extend([(axes[2], 4, "Вхідна напруга, В", "#087f74"),
                          (axes[3], 5, "Батарея, Вт   ·   + заряд   /   − розряд", "#7843b8")])
        outages = []
        for left, right in zip(rows, rows[1:]):
            if not left[3] and right[0] - left[0] <= gap_seconds:
                if outages and outages[-1][1] == left[0]:
                    outages[-1][1] = right[0]
                else:
                    outages.append([left[0], right[0]])
        figure.subplots_adjust(left=0.10, right=0.97, bottom=0.15, top=0.82, hspace=0.55)
        figure.text(0.10, 0.95, "Енергомоніторинг", fontsize=20, weight="bold", color="#142b45")
        figure.text(
            0.10, 0.90,
            f"{PERIODS[period][1]}  ·  {start.astimezone(zone):%d.%m.%Y %H:%M} — "
            f"{end.astimezone(zone):%d.%m.%Y %H:%M}",
            fontsize=10, color="#52677c",
        )
        for axis, column, title, color in specs:
            for begin, finish in outages:
                axis.axvspan(datetime.fromtimestamp(begin, timezone.utc),
                             datetime.fromtimestamp(finish, timezone.utc), color="#ffe2df")
            axis.set_facecolor("white")
            axis.set_title(title, loc="left", fontsize=12, weight="bold", color="#142b45", pad=10)
            axis.grid(axis="both", color="#e3eaf2", linewidth=0.7)
            axis.set_axisbelow(True)
            for spine in axis.spines.values():
                spine.set_color("#d5dfeb")
            axis.tick_params(colors="#52677c", labelsize=9)
            dates, values = chart_series(rows, column, gap_seconds)
            if any(math.isfinite(value) for value in values):
                axis.plot(dates, values, color=color, linewidth=1.6, marker=".", markersize=3)
            else:
                axis.text(0.5, 0.5, "Немає показників", ha="center", transform=axis.transAxes, color="#52677c")
            axis.set_xlim(start, end)
        battery.set_ylim(-3, 103)
        battery.set_yticks([0, 25, 50, 75, 100])
        load.set_ylim(bottom=0)
        locator = AutoDateLocator(tz=zone, minticks=4, maxticks=7)
        load.xaxis.set_major_locator(locator)
        load.xaxis.set_major_formatter(DateFormatter("%H:%M" if period == "day" else "%d.%m\n%H:%M", tz=zone))
        figure.text(
            0.10, 0.035,
            f"Час: {zone}  ·  Прогалини на лініях — немає свіжих даних\n"
            "Рожеве тло позначає відсутність мережі за показниками інвертора.",
            fontsize=9, color="#52677c", linespacing=1.6,
        )
        image = BytesIO()
        image.name = f"telemetry-{period}.png"
        figure.savefig(image, format="png", facecolor=figure.get_facecolor())
        figure.clear()
        image.seek(0)
        return image
