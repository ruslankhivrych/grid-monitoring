import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
import dtek
from config import Limits
from storage import Storage

NOW = datetime(2026, 12, 21, 7, 30, tzinfo=dtek.ZONE)
TS = int(NOW.timestamp())
CFG = SimpleNamespace(dtek_group="4.2", limits=Limits(capacity_wh=5000),
                      dtek_efficiency=90, allowed_chat_ids={1, 2}, stale_minutes=15,
                      stale_after_minutes=15)


def page(hours, tomorrow=None, now=NOW):
    days = {}
    for offset, values in enumerate((hours, tomorrow)):
        if values is None:
            continue
        start = (now+timedelta(days=offset)).replace(hour=0, minute=0)
        days[str(int(start.timestamp()))] = {
            "GPV4.2": {str(i): values.get(i, "yes") for i in range(1,25)}}
    return "DisconSchedule.fact = " + json.dumps({
        "data": days, "update": now.strftime("%d.%m.%Y %H:%M")}) + "</script>"


@pytest.fixture
def db():
    db = Storage(":memory:")
    db.add_subscriber(1)
    db.set_value("dtek_cache", json.dumps(dtek.parse_page(page({9:"no",10:"first"}), NOW)))
    yield db
    db.close()


def test_halves_and_midnight():
    data = dtek.parse_page(page({9:"no", 10:"first", 24:"second"}, {1:"no"}), NOW)
    windows, known = dtek.intervals(data, "4.2", NOW)
    assert known == [True, True]
    assert windows == [[TS+1800, TS+7200], [TS+16*3600, TS+17*3600+1800]]
    assert dtek.intervals(data, "1.1", NOW) == ([], [False,False])


@pytest.mark.parametrize("month,day,length", [(3,29,23), (10,25,25)])
def test_dst(month, day, length):
    date = datetime(2026, month, day, tzinfo=dtek.ZONE)
    data = dtek.parse_page(page(dict.fromkeys(range(1,25),"no"), now=date), date)
    a,b = dtek.intervals(data, "4.2", date)[0][0]
    assert b-a == length*3600


@pytest.mark.parametrize("html", ["", "DisconSchedule.fact = {}",
                                   page({9:"maybe"}), page({}, now=NOW-timedelta(days=1))])
def test_bad_schedule_never_means_power_present(html):
    with pytest.raises((KeyError,ValueError)):
        dtek.parse_page(html,NOW)


def test_reminders_replace_cancel_expire(db):
    db.add_subscriber(2)
    db.set_value("notify_2_dtek", 0)
    for _ in range(2):
        dtek.reminders(db, CFG, NOW)
    assert len(db.pending_notifications()) == 1
    old = db.pending_notifications()[0][0]
    db.set_value("dtek_cache", json.dumps(dtek.parse_page(page({9:"no"}),NOW)))
    dtek.reminders(db, CFG, NOW)
    assert not db.still_pending(old, TS)
    assert len(db.pending_notifications()) == 1
    db.set_value("dtek_cache", json.dumps(dtek.parse_page(page({}),NOW)))
    dtek.reminders(db, CFG, NOW)
    assert not db.pending_notifications()
    db.set_value("dtek_cache", json.dumps(dtek.parse_page(page({9:"no"}),NOW)))
    dtek.reminders(db, CFG, NOW)
    assert len(db.ready_notifications(TS+1)) == 1
    assert not db.ready_notifications(TS+1800)


def test_stale_schedule(db):
    now = NOW + timedelta(minutes=16)
    dtek.reminders(db, CFG, now)
    assert not db.pending_notifications()
    assert "недоступний" in dtek.describe(db, CFG, 1, now)


def test_load_and_reserve(db):
    for offset in (900,450,0):
        db.add_telemetry(TS-offset,60,900,True)
    assert "Запас ≈ 30 хв" in dtek.describe(db, CFG, 1, NOW)
    shortage = dtek.estimate(db, CFG, NOW, 10800)
    assert "1 год" in shortage and "600 Вт" in shortage
    assert "межі" in dtek.estimate(db, CFG, NOW, 3600, open_end=True)
    assert "свіжих" in dtek.estimate(db, CFG, NOW+timedelta(hours=1), 3600)


def test_soc_only_during_outage(db):
    cfg = SimpleNamespace(**{**vars(CFG),"limits":Limits()})
    for i in range(4):
        db.add_telemetry(TS-900+i*300,63-i,None,False)
    assert "вже відсутня" in dtek.estimate(db,cfg,NOW,3600)
    assert "За темпом" in dtek.estimate(db,cfg,NOW,3600,ongoing=True)


def test_cache_limits_fetches(monkeypatch, db):
    fact = json.loads(page({}).split(" = ")[1].split("<")[0])
    for rows in fact["data"].values():
        rows.update({"GPV"+g: rows["GPV4.2"] for g in dtek.GROUPS})
    html = "DisconSchedule.fact = " + json.dumps(fact)
    get = AsyncMock(return_value=SimpleNamespace(text=html,raise_for_status=lambda:None))
    monkeypatch.setattr(dtek.httpx.AsyncClient,"get",get)
    for _ in range(2):
        asyncio.run(dtek.refresh(db, NOW))
    get.assert_awaited_once_with(dtek.URL)
    assert "немає планових" in dtek.describe(db,CFG,1,NOW)


def test_capacity_required_before_outage(db):
    cfg = SimpleNamespace(**{**vars(CFG),"limits":Limits()})
    db.add_telemetry(TS, 60, 400, True)
    assert "BATTERY_CAPACITY_WH" in dtek.estimate(db,cfg,NOW,3600)


def test_stale_cache_removes_unsent_only(db):
    db.queue_for_chat(1, "regular")
    dtek.reminders(db, CFG, NOW)
    assert len(db.pending_notifications()) == 2
    dtek.reminders(db, CFG, NOW+timedelta(minutes=16))
    assert [r[2] for r in db.pending_notifications()] == ["regular"]


def mirror():
    return dict(regionId="kyiv-region", lastUpdated=NOW.isoformat(), lastUpdateStatus={"ok":True},
                fact=json.loads(page({9:"no",10:"first"}).split(" = ")[1].split("<")[0]))


@pytest.mark.parametrize("primary", ["<html>NOINDEX</html>", page({}).replace("GPV4.2","GPV1.1"),
                                     dtek.httpx.ReadTimeout("timeout")])
def test_backup_42(monkeypatch, db, primary):
    db.set_value("dtek_cache", "null")
    if isinstance(primary, str):
        primary = SimpleNamespace(text=primary, raise_for_status=lambda:None)
    get = AsyncMock(side_effect=[primary, SimpleNamespace(json=mirror, raise_for_status=lambda:None)])
    monkeypatch.setattr(dtek.httpx.AsyncClient,"get",get)
    asyncio.run(dtek.refresh(db, NOW))
    assert [c.args[0] for c in get.await_args_list] == [dtek.URL,dtek.MIRROR]
    text = dtek.describe(db, CFG, 1, NOW)
    assert "08:00–09:30" in text and "Резервне" in text
    dtek.reminders(db, CFG, NOW)
    assert len(db.pending_notifications()) == 1
    db.set_value("dtek_group_1","1.1")
    assert "08:00" not in dtek.describe(db, CFG, 1, NOW)


@pytest.mark.parametrize("change", [
    {"regionId":"kyiv"}, {"lastUpdated":(NOW-timedelta(days=2)).isoformat()},
    {"lastUpdateStatus":{"ok":False}}, {"lastUpdated":"invalid"},
    {"fact":{"data":{}}}, {"lastUpdated":(NOW+timedelta(hours=1)).isoformat()},
])
def test_invalid_backup(change):
    with pytest.raises(ValueError):
        dtek.parse_mirror({**mirror(), **change}, NOW)


def test_incomplete_backup():
    payload = mirror()
    next(iter(payload["fact"]["data"].values()))["GPV4.2"].pop("24")
    with pytest.raises(ValueError):
        dtek.parse_mirror(payload,NOW)


def test_both_unavailable(monkeypatch,db):
    get = AsyncMock(side_effect=dtek.httpx.ReadTimeout("timeout"))
    monkeypatch.setattr(dtek.httpx.AsyncClient,"get",get)
    asyncio.run(dtek.refresh(db,NOW))
    assert "08:00" in dtek.describe(db, CFG, 1, NOW)
    assert "недоступний" in dtek.describe(db, CFG, 1, NOW+timedelta(minutes=16))
