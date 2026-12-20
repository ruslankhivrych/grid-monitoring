"""Read-only Modbus TCP adapter. Register addresses are zero-based."""
import json
import logging
import math
from datetime import datetime, timezone

from pymodbus.client import AsyncModbusTcpClient
from fsolar import Snapshot, grid_state, GridState

FIELDS = {"voltage", "frequency", "soc", "batt_power", "batt_voltage", "batt_current",
          "load_power", "grid_import_w"}


def parse_map(raw):
    try:
        specs = json.loads(raw)
        if not isinstance(specs, dict) or "voltage" not in specs or specs.keys() - FIELDS:
            raise ValueError
        for spec in specs.values():
            bank, address, kind, scale = spec
            if bank not in ("input", "holding") or kind not in ("u16", "i16", "u32", "i32"):
                raise ValueError
            if type(address) is not int or not 0 <= address <= (65534 if kind.endswith("32") else 65535):
                raise ValueError
            if type(scale) not in (int, float) or not math.isfinite(scale) or not scale:
                raise ValueError
        return specs
    except (ValueError, TypeError, OverflowError) as exc:
        raise SystemExit("Перевірте MODBUS_MAP і наявність voltage") from exc


class LocalSource:
    def __init__(self, cfg, fallback=None):
        self.cfg = cfg
        self.fallback = fallback

    async def get_snapshot(self):
        try:
            return await self.read()
        except Exception as exc:
            if self.fallback is None:
                raise
            logging.warning("Modbus failed (%s), using FSolar", type(exc).__name__)
            return await self.fallback.get_snapshot()

    async def read(self):
        cfg = self.cfg
        client = AsyncModbusTcpClient(cfg.modbus_host, port=cfg.modbus_port, timeout=3, retries=0)
        values = dict(frequency=None, soc=None, batt_voltage=None, batt_current=None)
        try:
            if not await client.connect():
                raise ConnectionError("Modbus unavailable")
            for name, (bank, address, kind, scale) in cfg.registers.items():
                read = client.read_input_registers if bank == "input" else client.read_holding_registers
                size = 2 if kind.endswith("32") else 1
                result = await read(address, count=size, device_id=cfg.modbus_unit)
                if result.isError() or len(result.registers) != size:
                    raise ValueError("Invalid Modbus response")
                raw = b"".join(word.to_bytes(2, "big") for word in result.registers)
                value = int.from_bytes(raw, "big", signed=kind.startswith("i")) * scale
                if not math.isfinite(value):
                    raise ValueError("Invalid reading")
                values[name] = value
        finally:
            client.close()
        if values["soc"] is not None:
            if not 0 <= values["soc"] <= 100:
                raise ValueError("Invalid SOC")
            values["soc"] = int(values["soc"])
        if not 0 <= values["voltage"] <= 500:
            raise ValueError("Invalid AC voltage")
        if "grid_import_w" in values:
            values["grid_import_w"] = max(0, values["grid_import_w"])
        return Snapshot(is_present=grid_state(values["voltage"], "") is GridState.PRESENT,
                        timestamp=datetime.now(timezone.utc), work_mode="", source="modbus", **values)

    async def aclose(self):
        if self.fallback:
            await self.fallback.aclose()
