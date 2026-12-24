import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from config import Limits
from diagnostics import details, sync, history
from fsolar import FSolarClient, parse_snapshot
from insights import check_alerts, history_runtime
from storage import Storage
import dtek

TS = 1798109400
NOW = datetime.fromtimestamp(TS,timezone.utc)


@pytest.fixture
def db():
    store = Storage(":memory:")
    store.add_subscriber(123)
    yield store
    store.close()


def test_live_shape(db):
    s = parse_snapshot(dict(deviceModel="IVEM12048-II", tempMax="26", devTempMin=31,
                            devTempMax="61", bmsFlag=True, emsSoh="0", batCycleIndex=None,
                            ratedPower="12", acInPowerConvertion="1075", acRInPower="1221",
                            acTotalOutActPower=587, emsSoc=95, warningCount=0, wifiSignal="-47"))
    assert s.soh is None and s.cycles is None and s.bms
    assert s.input_w == 1075 and s.output_w == 587 and s.grid_import_w is None
    text = details(s)
    assert "SOH · —" in text and "61 °C" in text and "tempMax · 26 °C" in text
    db.add_telemetry(TS,95,506,True,s)
    assert db._db.execute("SELECT inverter_max,temp_max,bms,soh,cycles,input_w FROM telemetry").fetchone() == (61,26,1,None,None,1075)


def test_alarm_time_matches_device_display():
    from diagnostics import events
    records = events([dict(dataTime=1797221455000, dataTimeStr="2026-12-14 12:10",
                           timeZone="UTC+02:00", warnCode="4")], dtek.ZONE)
    assert "14.12 12:10" in next(iter(records.values()))


def test_nominal_capacity_while_charging(db):
    rows = [(TS-i*300,80,500,900,True) for i in range(4,-1,-1)]
    estimate = history_runtime(db,rows,Limits(capacity_wh=15000),900,efficiency=90)
    assert estimate.seconds == 9*3600


@pytest.mark.parametrize("raw,expected", [
    (dict(emsSoh=98,batCycleIndex=35),(98,35)),
    (dict(emsSoh=0,battSoh=90,batCycleIndex=0),(90,0)),
    (dict(emsSoh=110,battSoh=-1,batCycleIndex=-1),(None,None)),
    (dict(emsSoh="NaN",batCycleIndex="12.2"),(None,None)),
])
def test_battery_health(raw, expected):
    s = parse_snapshot(raw)
    assert (s.soh,s.cycles) == expected


def test_bms_temperature_rearm(db):
    for i, fails in enumerate((True,True,False,True)):
        s = parse_snapshot(dict(bmsFlag=not fails,devTempMax=72 if fails else 60))
        db.add_telemetry(TS+i,50,400,True,s)
        check_alerts(db,s,TS+i,Limits(inverter_c=70),900,False)
    assert len(db.pending_notifications()) == 4


def test_alarms_survive_restart(tmp_path):
    path = str(tmp_path/"alarms.db")
    store = Storage(path)
    store.add_subscriber(1)
    store.add_subscriber(2)
    store.set_value("notify_2_alarms",0)
    old = dict(dataTime=(TS-100)*1000,warnCode="4",warringName="Abnormal Mains Power Supply")
    new = dict(dataTime=TS*1000,warnCode="80",warringName="BMS Communication Missed Warning")
    api = SimpleNamespace(get_alarms=AsyncMock(side_effect=[[old],RuntimeError(),[old,new,new],[new]]))
    for i in range(4):
        asyncio.run(sync(store,api,NOW,timezone.utc))
        if i < 2:
            assert not store.pending_notifications()
            assert "живлення" in history(store,timezone.utc)
        store.close()
        store = Storage(path)
    result = store.pending_notifications()
    assert len(result)==1 and result[0][1]==1 and "BMS" in result[0][2]
    store.close()


def test_device_filter():
    async def run():
        client = FSolarClient("user","pwd","one")
        client._post = AsyncMock(return_value={"dataList":[{"deviceSn":"two"},{"deviceSn":"one"},{}]})
        try:
            assert await client.get_alarms() == [{"deviceSn":"one"}]
        finally:
            await client.aclose()
    asyncio.run(run())


def seed(db, n, solar=0):
    for i in range(n):
        start = TS-86400*(i+1)
        db.start_outage(start,80,True)
        for j in range(13):
            db.add_telemetry(start+300*j,80-j,1200,j==12,SimpleNamespace(pv_w=solar))
        db.end_outage(start+3600,68)


def test_empirical_dtek_no_double_losses(db):
    seed(db,6)
    assert db.empirical_wh(TS,900)==10000
    cfg = SimpleNamespace(limits=Limits(history=True),stale_after_minutes=15,dtek_efficiency=90)
    for j in range(4):
        db.add_telemetry(TS-900+300*j,60,1000,True)
    assert history_runtime(db,db.recent_samples(TS),cfg.limits,900).seconds == 14400
    result = dtek.estimate(db,cfg,NOW,10800)
    assert "За історією" in result and "Запас ≈ 1 год" in result


@pytest.mark.parametrize("n,solar,gap", [(4,0,900),(6,500,900),(6,0,100)])
def test_no_invalid_history(db,n,solar,gap):
    seed(db,n,solar)
    assert db.empirical_wh(TS,gap) is None
