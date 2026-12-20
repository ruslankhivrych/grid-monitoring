import asyncio
import sqlite3
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from billing import costs, integrate
from config import load_config
from dashboard import start_dashboard
from fsolar import FSolarClient
from local_source import LocalSource, parse_map
from storage import Storage


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    for key, val in {
        "GRID_SOURCE": "local", "MODBUS_HOST": "127.0.0.1",
        "MODBUS_MAP": '{"voltage":["input",10,"u16",0.1],"batt_power":["holding",20,"i16",1],'
                      '"grid_import_w":["input",30,"u32",1]}',
        "TELEGRAM_BOT_TOKEN": "SECRET", "DAY_RATE": "4,00", "NIGHT_RATE": "2",
        "DB_PATH": str(tmp_path / "bot.db"), "WEB_PORT": "0",
    }.items():
        monkeypatch.setenv(key, val)
    for key in ("FSOLAR_USERNAME", "FSOLAR_PASSWORD", "FSOLAR_DEVICE_SN"):
        monkeypatch.delenv(key, raising=False)
    return load_config()


def test_real_tcp_reads_and_scaling(cfg):
    seen = []

    async def inverter(reader, writer):
        try:
            for _ in range(3):
                request = await reader.readexactly(12)
                unit, fn, address, count = struct.unpack(">BBHH", request[6:])
                seen.append((unit, fn, address, count))
                raw = {10: 2310, 20: 65536-400, 30: 1234}[address].to_bytes(count*2, "big")
                writer.write(request[:4] + struct.pack(">HBBB", 3+len(raw), unit, fn, len(raw)) + raw)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def scenario():
        from dataclasses import replace
        async with await asyncio.start_server(inverter, "127.0.0.1", 0) as server:
            local = LocalSource(replace(cfg, modbus_port=server.sockets[0].getsockname()[1]))
            return await local.get_snapshot()

    snap = asyncio.run(scenario())
    assert seen == [(1, 4, 10, 1), (1, 3, 20, 1), (1, 4, 30, 2)]
    assert snap.is_present and snap.voltage == 231 and snap.source == "modbus"
    assert snap.batt_power == -400 and snap.grid_import_w == 1234


@pytest.mark.parametrize("spec", ["{}", "bad", '{"voltage":["write",1,"u16",1]}',
                                  '{"voltage":["input",65535,"i32",1]}',
                                  '{"voltage":["holding",1,"u16",0]}'])
def test_invalid_map(spec):
    with pytest.raises(SystemExit):
        parse_map(spec)


def test_cloud_fallback(cfg):
    cloud = SimpleNamespace(get_snapshot=AsyncMock(return_value="fallback"))
    source = LocalSource(cfg, cloud)
    source.read = AsyncMock(side_effect=ConnectionError)
    assert asyncio.run(source.get_snapshot()) == "fallback"
    source.fallback = None
    with pytest.raises(ConnectionError):
        asyncio.run(source.get_snapshot())


@pytest.mark.parametrize("value,expected", [(None, None), ("bad", None), (-100, 0), (200, 200)])
def test_configured_cloud_meter(value, expected):
    async def run():
        client = FSolarClient("a", "b", "c", import_field="meter")
        client._post = AsyncMock(return_value={"meter": value, "totalConsumPower": 4500})
        try:
            return await client.get_snapshot()
        finally:
            await client.aclose()
    assert asyncio.run(run()).grid_import_w == expected


def test_split_and_ignore_missing(cfg):
    zone = ZoneInfo("Europe/Kyiv")
    t = int(datetime(2026, 5, 1, 23, tzinfo=zone).timestamp())
    rows = [(t-300, 0), (t+300, 1200), (t+600, None), (t+900, 1000), (t+2000, 500)]
    assert integrate(rows, t-300, t+2000, cfg, zone) == pytest.approx((.025, .075, 600))


@pytest.mark.parametrize("month,day,hours", [(3, 29, 7), (10, 25, 9)])
def test_night_dst(cfg, month, day, hours):
    zone = ZoneInfo("Europe/Kyiv")
    t = int(datetime(2026, month, day-1, 23, tzinfo=zone).timestamp())
    end = int(datetime(2026, month, day, 7, tzinfo=zone).timestamp())
    rows = [(i, 1000) for i in range(t, end+1, 900)]
    assert integrate(rows, t, end, cfg, zone) == pytest.approx((0, hours, hours*3600))


def test_costs_and_read_only_dashboard(cfg):
    db = Storage(cfg.db_path)
    now = datetime(2026, 6, 2, 12, tzinfo=timezone.utc)
    ts = int(now.timestamp())
    db.add_telemetry(ts-1200, 40, 5000, True)
    assert "Бракує" in costs(db, cfg, now)
    for t in (ts-900, ts):
        db.add_telemetry(t, 42, 5000, True, SimpleNamespace(grid_import_w=1000, source="modbus"))
    assert "1.00 грн" in costs(db, cfg, now)
    db.close()
    reader = Storage.reader(cfg.db_path)
    with pytest.raises(sqlite3.OperationalError):
        reader._db.execute("DELETE FROM telemetry")
    reader.close()
    server = start_dashboard(cfg, timezone.utc)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
            home = client.get("/")
            assert "Modbus TCP" in home.text and "SECRET" not in home.text
            assert client.get("/week.png").content.startswith(b"\x89PNG")
            assert client.get("/.env").status_code == 404
            assert client.get("/", headers={"Host": "example.org"}).status_code == 403
            assert client.post("/").status_code == 501
    finally:
        server.shutdown()
        server.server_close()


def test_standalone_without_cloud_or_telegram(cfg, monkeypatch):
    monkeypatch.setenv("STANDALONE", "1")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    with pytest.raises(SystemExit, match="WEB_PORT"):
        load_config()
    monkeypatch.setenv("WEB_PORT", "8787")
    assert load_config().standalone


@pytest.mark.parametrize("key,raw", [("DAY_RATE", "nan"), ("NIGHT_RATE", "-5"),
                                      ("NIGHT_END", "23"), ("WEB_PORT", "65536"),
                                      ("MODBUS_UNIT", "0"), ("GRID_SOURCE", "other")])
def test_invalid_settings(cfg, monkeypatch, key, raw):
    monkeypatch.setenv(key, raw)
    with pytest.raises(SystemExit):
        load_config()


def test_standalone_end_to_end(cfg, monkeypatch):
    import os
    import socket
    import subprocess
    import time
    from threading import Thread

    monkeypatch.setenv("STANDALONE", "1")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    monkeypatch.setenv("MODBUS_MAP", '{"voltage":["input",10,"u16",0.1]}')
    with socket.socket() as web:
        web.bind(("127.0.0.1", 0))
        port = web.getsockname()[1]
    monkeypatch.setenv("WEB_PORT", str(port))
    with socket.socket() as meter:
        meter.bind(("127.0.0.1", 0))
        meter.listen()
        meter.settimeout(25)
        monkeypatch.setenv("MODBUS_PORT", str(meter.getsockname()[1]))

        def serve():
            connection, _ = meter.accept()
            with connection:
                request = connection.makefile("rb").read(12)
                connection.sendall(request[:4] + struct.pack(">HBBBH", 5, 1, 4, 2, 2310))

        thread = Thread(target=serve, daemon=True)
        thread.start()
        script = Path(__file__).resolve().parents[1] / "src" / "bot.py"
        with subprocess.Popen([sys.executable, str(script)], env=os.environ.copy()) as process:
            try:
                deadline = time.monotonic()+20
                with httpx.Client(trust_env=False) as client:
                    while time.monotonic() < deadline:
                        assert process.poll() is None
                        try:
                            response = client.get(f"http://127.0.0.1:{port}/")
                            if "231 В" in response.text and "Modbus TCP" in response.text:
                                break
                        except httpx.ConnectError:
                            pass
                        time.sleep(.1)
                    else:
                        pytest.fail("No local telemetry on dashboard")
            finally:
                process.terminate()
        thread.join(2)


def test_single_zone_uses_day_rate_at_night(cfg, monkeypatch):
    monkeypatch.setenv("DAY_RATE", "4.32")
    monkeypatch.setenv("NIGHT_RATE", "")
    settings = load_config()
    assert settings.day_rate == settings.night_rate == 4.32
