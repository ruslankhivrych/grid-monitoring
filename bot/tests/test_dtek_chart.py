from datetime import timedelta
import json

from PIL import Image
from test_dtek import NOW, TS, CFG, db, page, dtek, Storage
import dtek_chart as chart


def schedule(hours, tomorrow=None):
    return dtek.parse_page(page(hours,tomorrow),NOW)


def set_schedule(db, hours, tomorrow=None):
    db.set_value("dtek_cache",json.dumps(schedule(hours,tomorrow)))
    chart.changes(db,CFG,NOW)


def test_full_day_and_unknown_tomorrow(db):
    hours = {**dict.fromkeys(range(7,13),"no"),**dict.fromkeys(range(16,20),"no"),22:"first"}
    data = schedule(hours)
    view = chart.days(db,CFG,NOW+timedelta(hours=6),data,"4.2")
    assert chart.ranges(view[0]) == "06:00–12:00, 15:00–19:00, 21:00–21:30"
    assert view[0].total == 37800
    assert not view[1].known
    with chart.render(view,"4.2",NOW,data) as image:
        with Image.open(image) as png:
            assert png.size == (1500,1110)
            png.verify()


def test_midnight_split(db):
    a,b = chart.days(db,CFG,NOW,schedule({24:"second"},{1:"no"}),"4.2")
    assert chart.ranges(a) == "23:30–24:00"
    assert chart.ranges(b) == "00:00–01:00"
    assert (a.total,b.total) == (1800,3600)


def test_comparison_excludes_missing_samples(db):
    for minutes in [-45,-35,-25,-20,0]:
        db.add_telemetry(TS+minutes*60,50,400,False)
    day = chart.days(db,CFG,NOW,schedule({8:"first"}),"4.2")[0]
    assert day.off == day.covered == 1500
    assert day.outside == 900
    assert len(day.actual) == 1


def test_known_day_without_outages(db):
    days = chart.days(db,CFG,NOW,schedule({},{}),"4.2")
    assert all(day.known and day.total == 0 and not day.actual for day in days)


def test_revision_first_fetch_silent_and_replacement(db):
    set_schedule(db,{9:"no"})
    assert not db.pending_notifications()
    set_schedule(db,{10:"second"})
    assert "09:30–10:00" in db.pending_notifications()[0][2]
    set_schedule(db,{})
    assert len(db.pending_notifications()) == 1
    assert "Без планових" in db.pending_notifications()[0][2]
    db.cancel_dtek(1)
    assert len(db.pending_notifications()) == 1
    assert not db.ready_notifications(TS+86400)


def test_publish_tomorrow_and_restart(tmp_path):
    path = str(tmp_path/"history.db")
    store = Storage(path)
    store.add_subscriber(1)
    set_schedule(store,{})
    set_schedule(store,{}, {5:"first"})
    entry = store.pending_notifications()[0]
    assert "Опубліковано" in entry[2] and "04:00–04:30" in entry[2]
    store.mark_notification_sent(entry[0])
    store.close()
    store = Storage(path)
    set_schedule(store,{})
    set_schedule(store,{}, {5:"first"})
    assert not store.pending_notifications()
    store.close()


def test_revisions_per_chat(db):
    db.add_subscriber(2)
    db.set_value("notify_2_revisions",0)
    set_schedule(db,{})
    set_schedule(db,{8:"no"})
    assert [row[1] for row in db.pending_notifications()] == [1]
    db.remove_subscriber(1)
    assert not db.pending_notifications()
    assert not db.get_value("dtek_history_1")
