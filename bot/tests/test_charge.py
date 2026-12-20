import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
import charge


@pytest.fixture
def cfg():
    return Obj(control=charge.Control(123, 40, (5,10,15), 10, "від мережі"),
               allowed_chat_ids={123}, modbus_host="localhost", modbus_port=502, modbus_unit=1)


def update(data):
    q = Obj(data=data, message=Obj(message_id=11), answer=AsyncMock(), edit_message_text=AsyncMock())
    return Obj(callback_query=q, effective_chat=Obj(id=123, type="private"), effective_user=Obj(id=123))


@pytest.mark.parametrize("values,change,writes,ok", [
    ([100,150],(10,15),1,True), ([100,50],(10,5),1,True),
    ([100,100],(10,15),1,False), ([50],(10,15),0,False),
    ([100],(10,99),0,False), ([50],(5,15),0,False), ([101],(10,15),0,False),
])
def test_read_write_verify(monkeypatch, cfg, values, change, writes, ok):
    client = Mock(connect=AsyncMock(return_value=True),
                  read_holding_registers=AsyncMock(side_effect=[
                      Obj(registers=[v], isError=lambda:False) for v in values]),
                  write_register=AsyncMock(return_value=Obj(isError=lambda:False)))
    monkeypatch.setattr(charge, "AsyncModbusTcpClient", Mock(return_value=client))
    if ok:
        assert asyncio.run(charge.setpoint(cfg, change)) == change[1]
        client.write_register.assert_awaited_once_with(40, change[1]*10, device_id=1)
    else:
        with pytest.raises(ValueError):
            asyncio.run(charge.setpoint(cfg, change))
    assert client.write_register.await_count == writes
    client.close.assert_called_once()


@pytest.mark.parametrize("action", ["yes","no","expired","another","group","disabled","wrong"])
def test_private_single_use_confirmation(cfg, monkeypatch, action):
    setpoint = AsyncMock(return_value=15)
    monkeypatch.setattr(charge,"setpoint",setpoint)
    context = Obj(user_data={})
    asyncio.run(charge.callback(update("charge:10:15"),context,cfg))
    setpoint.assert_not_awaited()
    token, *rest = context.user_data["confirm_charge"]
    req = update(f"charge:{'no' if action=='no' else 'yes'}:{token}")
    if action == "expired":
        rest[1] = 0
        context.user_data["confirm_charge"] = (token,*rest)
    if action == "another":
        req.effective_user.id = 555
    if action == "group":
        req.effective_chat.type = "group"
    if action == "disabled":
        cfg.control = None
    if action == "wrong":
        req.callback_query.message.message_id = 100
    for _ in range(2):
        asyncio.run(charge.callback(req,context,cfg))
    assert setpoint.await_count == int(action=="yes")


def test_control_requires_explicit_configuration(monkeypatch):
    monkeypatch.delenv("CHARGE_OWNER_ID", raising=False)
    assert charge.settings({123},"local",{}) is None
    for k,v in dict(OWNER_ID="123", REGISTER="40", UNITS_PER_AMP="10",
                    ALLOWED_AMPS="5,10", SCOPE="grid").items():
        monkeypatch.setenv("CHARGE_"+k,v)
    assert charge.settings({123},"local",{}).values == (5,10)
    for ids, source, registers in [({123},"cloud",{}), ({456},"local",{}),
                                   ({123},"local",{"voltage":["holding",39,"u32",1]})]:
        with pytest.raises(SystemExit):
            charge.settings(ids,source,registers)
