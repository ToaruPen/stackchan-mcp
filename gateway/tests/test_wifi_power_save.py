"""WiFi power-save leases of mixed strength."""

from __future__ import annotations

from typing import Any

import pytest

from stackchan_mcp import wifi_power_save
from stackchan_mcp.wifi_power_save import acquire_wifi_power_save, release_wifi_power_save


class Device:
    def __init__(self) -> None:
        self.mode = "max_modem"
        self.sets: list[str] = []

    async def call_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], None]:
        assert name == "self.wifi.set_power_save"
        previous, self.mode = self.mode, args["mode"]
        self.sets.append(args["mode"])
        return {"ok": True, "previous": previous, "current": self.mode}, None


@pytest.fixture(autouse=True)
def _clean() -> None:
    wifi_power_save._clear_for_tests()


@pytest.mark.asyncio
async def test_strongest_lease_wins_and_previous_mode_returns() -> None:
    device = Device()
    await acquire_wifi_power_save(device, "min_modem")
    await acquire_wifi_power_save(device)  # stream wants the radio on
    assert device.mode == "none"

    await release_wifi_power_save(device)
    assert device.mode == "min_modem"  # the scan still holds its lease

    await release_wifi_power_save(device, "min_modem")
    assert device.mode == "max_modem"
    assert device.sets == ["min_modem", "none", "min_modem", "max_modem"]


@pytest.mark.asyncio
async def test_weaker_lease_does_not_downgrade_an_active_stream() -> None:
    device = Device()
    await acquire_wifi_power_save(device)
    await acquire_wifi_power_save(device, "min_modem")
    await release_wifi_power_save(device, "min_modem")
    assert device.sets == ["none"]
    await release_wifi_power_save(device)
    assert device.mode == "max_modem"


@pytest.mark.asyncio
async def test_unknown_lease_mode_is_rejected() -> None:
    with pytest.raises(ValueError):
        await acquire_wifi_power_save(Device(), "max_modem")
