"""Optional loopback-only dashboard. Each request has a read-only connection."""
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from billing import costs
from charts import render_chart, PERIODS
from storage import Storage


def page(db, cfg, now, period):
    row = db.latest()
    cards = ""
    status, stamp, tone = "Очікуємо на виміри", "", "idle"
    if row:
        ts, present, soc, load, voltage, battery, power, source = row
        if -60 <= now.timestamp()-ts <= cfg.stale_after_minutes * 60:
            status, tone = ("Мережа є", "ok") if present else ("Мережа відсутня", "down")
        else:
            status = "Застарілі дані · стан невідомий"
        stamp = datetime.fromtimestamp(ts, now.tzinfo).strftime("%d.%m.%Y · %H:%M:%S")
        stamp += " · " + ("Modbus TCP" if source == "modbus" else "FSolar")
        for label, value, unit in [("Напруга", voltage, "В"), ("Заряд", soc, "%"),
                                   ("Навантаження", load, "Вт"), ("Імпорт", power, "Вт"),
                                   ("Батарея", battery, "Вт")]:
            reading = "—" if value is None else f"{value:,.0f} {unit}".replace(",", " ")
            cards += f"<article>{label}<strong>{reading}</strong></article>"
    links = "".join(f'<a class="{key == period}" href="/{key}">{title}</a>'
                    for key, (_, title) in PERIODS.items())
    chart = f'<img src="/{period}.png" alt="Графіки вимірів">' if row else ""
    bill = escape(costs(db, cfg, now))
    return f"""<!doctype html><html lang="uk"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60"><title>Енергомоніторинг</title>
<style>
*{{box-sizing:border-box}}body{{max-width:1080px;margin:32px auto;padding:0 4%;background:#f4f7fb;
color:#142b45;font:16px/1.55 system-ui}}header,nav,section{{display:flex;gap:12px;align-items:center;flex-wrap:wrap}}
header{{justify-content:space-between}}h1{{font-size:clamp(23px,4vw,34px);margin:0}}p{{color:#52677c}}
article,aside{{background:white;border:1px solid #dbe4ed;border-radius:14px;padding:16px;flex:1;min-width:138px}}
strong{{display:block;font-size:24px}}aside{{white-space:pre-line;margin-top:16px}}
b,a{{padding:7px 14px;border-radius:20px;background:#fff0ca}}.ok{{background:#ccf5df;color:#175239}}
.down{{background:#ffded8;color:#872419}}nav{{margin-top:24px}}a{{text-decoration:none;color:#142b45;background:white}}
.True{{color:white;background:#1947a5}}img{{width:100%}}</style>
<header><h1>Енергомоніторинг</h1><b class="{tone}">{status}</b></header>
<p>{stamp}</p><section>{cards}</section><aside>{bill}</aside><nav>{links}</nav>{chart}</html>""".encode()


def start_dashboard(cfg, zone):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self):
            port = self.server.server_port
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return self.send_error(403)
            image = self.path.endswith(".png")
            period = self.path[1:].removesuffix(".png") if self.path != "/" else "day"
            if period not in PERIODS:
                return self.send_error(404)
            now = datetime.now(zone)
            db = Storage.reader(cfg.db_path)
            try:
                if image:
                    start = now - timedelta(days=PERIODS[period][0])
                    rows = db.chart_rows(int(start.timestamp()), int(now.timestamp()))
                    with render_chart(rows, start, now, zone, period,
                                      gap_seconds=cfg.stale_after_minutes * 60) as png:
                        body = png.getvalue()
                else:
                    body = page(db, cfg, now, period)
            finally:
                db.close()
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if image else "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", cfg.web_port), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server
