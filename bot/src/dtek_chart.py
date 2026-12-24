"""Calendar view and per-chat revisions of the Kyiv region schedule."""
import json
import textwrap
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from io import BytesIO

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

import dtek
from charts import _render_lock
from monitoring import format_duration


@dataclass
class Day:
    start: int
    end: int
    known: bool
    plan: list
    actual: list
    covered: int
    outside: int

    @property
    def total(self):
        return sum(b-a for a,b in self.plan)

    @property
    def off(self):
        return sum(b-a for a,b,present in self.actual if not present)


def days(db, cfg, now, data, group, *, measurements=True):
    windows, known = dtek.intervals(data, group, now)
    gap = cfg.stale_after_minutes*60
    result = []
    for i in range(2):
        date = now.astimezone(dtek.ZONE).date()+timedelta(days=i)
        local = datetime.combine(date, time.min, dtek.ZONE)
        start, end = int(local.timestamp()), int((local+timedelta(days=1)).timestamp())
        plan = [(max(a,start),min(b,end)) for a,b in windows if a < end and b > start]
        day = Day(start,end,known[i],plan,[],0,0)
        result.append(day)
        if i or not measurements:
            continue
        rows = db.telemetry_between(start-gap, int(now.timestamp()))
        for left,right in zip(rows,rows[1:]):
            a,b = max(start,left[0]),right[0]
            if b <= a or right[0]-left[0] > gap:
                continue
            present = bool(left[3])
            day.covered += b-a
            if day.actual and day.actual[-1][1:] == (a,present):
                a = day.actual.pop()[0]
            day.actual.append((a,b,present))
        if day.known:
            overlap = sum(max(0,min(b,y)-max(a,x)) for a,b,on in day.actual if not on
                          for x,y in day.plan)
            day.outside = day.off-overlap
    return result


def clock(ts):
    return datetime.fromtimestamp(ts,dtek.ZONE).strftime("%H:%M")


def ranges(day):
    if not day.known:
        return "Ще немає графіка"
    return ", ".join(f"{clock(a)}–{clock(b) if b < day.end else '24:00'}"
                     for a,b in day.plan) or "Без планових відключень"


def duration(seconds):
    return format_duration(seconds) if seconds else "0 хв"


def changes(db, cfg, now):
    cache = dtek.cached(db,now)
    if not cache:
        return
    with db.transaction():
        for chat in db.subscribers():
            if chat not in cfg.allowed_chat_ids:
                continue
            group = dtek.group_for(db,cfg,chat)
            data = dtek.for_group(cache,group,now)
            key = f"dtek_history_{chat}"
            previous = json.loads(db.get_value(key) or "{}")
            if previous.get("group") != group:
                previous = {}
            current = {"group":group}
            for day in days(db,cfg,now,data,group,measurements=False):
                date = str(day.start)
                old = previous.get(date)
                if not day.known:
                    if old is not None:
                        current[date] = old
                    continue
                new = ranges(day)
                current[date] = new
                if not previous or old == new or not db.enabled(chat,"revisions"):
                    continue
                label = "Оновлено графік" if old else "Опубліковано графік"
                message = (f"🗓 {label} ДТЕК · {group} · "
                           f"{datetime.fromtimestamp(day.start,dtek.ZONE):%d.%m}\n")
                if old:
                    message += f"Було: {old}\n"
                message += f"Тепер: {new}\nРазом: {duration(day.total)} · /dtek"
                if data.get("mirror"):
                    message += "\nРезервне джерело · UA Power Guard Kit"
                db.queue_revision(chat,message,day.end)
            if current != previous:
                db.set_value(key,json.dumps(current,ensure_ascii=False))


def render(view, group, now, data):
    with _render_lock:
        fig = Figure(figsize=(10,7.4),dpi=150,facecolor="#f2f5fa")
        FigureCanvasAgg(fig)
        ax = fig.add_axes([0,0,1,1])
        ax.set_xlim(0,100)
        ax.set_ylim(100,0)
        ax.axis("off")
        ink, muted = "#152e46", "#485f76"
        on, off, unknown = "#43b59c", "#ec765d", "#dce3ed"

        def text(x,y,s,size=11,color=ink,bold=False,align="left"):
            ax.text(x,y,s,fontsize=size,color=color,fontweight="bold" if bold else "normal",
                    ha=align,va="center")

        def box(x,y,w,h,color):
            ax.add_patch(Rectangle((x,y),w,h,facecolor=color,edgecolor="none"))

        text(4,5,"Київська область",19,ink,True)
        text(96,5,f"Черга {group}",16,ink,True,"right")
        for x,color,label in [(4,on,"Світло є"),(29,off,"Відключення"),(59,unknown,"Немає даних")]:
            box(x,10,2,2.6,color)
            text(x+3,11.3,label,11,muted)
        for i,day in enumerate(view):
            y = 16 if not i else 63
            box(3,y,94,44 if not i else 29,"white")
            title = "Завтра" if i else "Сьогодні"
            date = datetime.fromtimestamp(day.start,dtek.ZONE)
            text(5,y+4,f"{title} · {date:%d.%m}",14,ink,True)
            total = duration(day.total) if day.known else "немає даних"
            text(95,y+4,f"За планом · {total}",12,ink,True,"right")
            def x(ts):
                return 15+79*(ts-day.start)/(day.end-day.start)
            bottom = y+18 if i else y+25
            for ts in range(day.start,day.end,3600):
                if (ts-day.start)%10800 == 0 and day.end-ts >= 7200:
                    text(x(ts),y+9,clock(ts)[:2],10,muted,align="center")
            text(94,y+9,"24",10,muted,align="center")
            text(5,y+15,"План",11,ink,True)
            box(15,y+12,79,6,on if day.known else unknown)
            for a,b in day.plan:
                box(x(a),y+12,x(b)-x(a),6,off)
            if not i:
                text(5,y+22,"Факт",11,ink,True)
                box(15,y+19,79,6,unknown)
                for a,b,present in day.actual:
                    box(x(a),y+19,x(b)-x(a),6,on if present else off)
            for ts in range(day.start+1800,day.end,1800):
                box(x(ts),y+12,.12 if ts%3600 else .21,bottom-y-12,"white")
            if not i:
                marker = x(now.timestamp())
                box(marker-.13,y+11,.26,15,ink)
                text(max(18,min(91,marker)),y+28,clock(now.timestamp()),10,ink,True,"center")
                summary = "Немає вимірів інвертора"
                if day.covered:
                    summary = f"Без мережі ≈ {duration(day.off)}"
                    if day.known:
                        summary += f"    ·    Поза планом ≈ {duration(day.outside)}"
                    summary += f"    ·    Виміри за {duration(day.covered)}"
                text(5,y+40,summary,10,muted)
            lines = textwrap.wrap(ranges(day),75,break_on_hyphens=False)
            text(5,y+(23 if i else 33),"\n".join(lines[:2]) + (" …" if len(lines)>2 else ""),11,ink,True)
        source = "UA Power Guard Kit" if data.get("mirror") else "ДТЕК"
        text(4,96,f"{source}   /   Оновлено {data['updated']}   /   Київський час",10,muted)
        image = BytesIO()
        image.name = "dtek.png"
        fig.savefig(image,format="png")
        fig.clear()
        image.seek(0)
        return image
