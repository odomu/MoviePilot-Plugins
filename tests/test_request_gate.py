from email.utils import formatdate
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plugin_env import REPO_ROOT, install_app_mocks, load_module, register_package


PLUGIN = Path(REPO_ROOT) / "plugins.v2" / "cloudsubscribe"
WALL_TIME = 1_800_000_000


def load_gate(name, clock):
    install_app_mocks()
    http = load_module(name, str(PLUGIN / "utils" / "http_client.py"))
    vars(http)["time"] = SimpleNamespace(time=lambda: clock.wall, monotonic=lambda: clock.monotonic)
    return http


@pytest.mark.parametrize(("status", "header", "expected"), [
    (429, "600", 600),
    (429, "90000", 90000),
    (429, formatdate(WALL_TIME + 600, usegmt=True), 600),
    (429, "-1", 60),
    (429, "inf", 60),
    (429, "0", 0),
    (503, "", 5),
    (503, "600", 600),
    (403, "600", 0),
])
def test_response_cooldown(status, header, expected):
    clock = SimpleNamespace(wall=WALL_TIME, monotonic=100)
    http = load_gate("request_gate_test.http", clock)
    gate = http.RequestGate("测试渠道", request_interval=1)
    response = SimpleNamespace(status_code=status, headers={"Retry-After": header})

    gate.run(lambda: response)

    assert gate.cooldown_remaining == expected
    assert gate.cooldown_status == (status if expected else 0)


def test_shared_cooldown_survives_restart(tmp_path, monkeypatch):
    install_app_mocks("app.core", "app.utils", "app.utils.string")
    settings = SimpleNamespace(DB_TIMEOUT=5, DB_POOL_TIMEOUT=5)
    monkeypatch.setitem(sys.modules, "app.core.config", SimpleNamespace(settings=settings))
    monkeypatch.setitem(sys.modules, "app.core.cache", SimpleNamespace(TTLCache=dict))
    prefix = "request_gate_storage_test"
    for package in ("core", "drive", "search", "utils"):
        register_package(f"{prefix}.{package}", paths=[str(PLUGIN / package)])
    storage = load_module(f"{prefix}.core.storage", str(PLUGIN / "core" / "storage.py"))
    owner = SimpleNamespace(get_data_path=lambda: tmp_path)
    clock = SimpleNamespace(wall=WALL_TIME, monotonic=100)
    first = load_gate(f"{prefix}.first_http", clock)
    store = storage.CloudSubscribeDataStore(owner)
    first.RequestGate.cooldown_store = store
    try:
        gate = first.RequestGate.shared("渠道 A", "账号 A", request_interval=1)
        response = SimpleNamespace(status_code=429, headers={"retry-after": "600"})
        gate.run(lambda: response)
        changed = first.RequestGate.shared("渠道 A", "账号 A", request_interval=2)
        changed.activate_cooldown(30, status=503)
        assert changed.cooldown_remaining == 600
    finally:
        store.close()

    clock.wall += 23
    clock.monotonic = 15  # 重启后单调时钟不沿用旧值。
    restarted = load_gate(f"{prefix}.restarted_http", clock)
    store = storage.CloudSubscribeDataStore(owner)
    restarted.RequestGate.cooldown_store = store
    request = Mock(return_value=SimpleNamespace(status_code=200))
    try:
        gate = restarted.RequestGate.shared("渠道 A", "账号 A", request_interval=3)
        with pytest.raises(restarted.RequestGateCooldown) as error:
            gate.run(request)
        request.assert_not_called()
        assert (error.value.remaining, error.value.status) == (577, 429)
        assert restarted.RequestGate.shared("渠道 A", "账号 B", request_interval=1).cooldown_remaining == 0
        assert restarted.RequestGate.shared("渠道 B", "账号 A", request_interval=1).cooldown_remaining == 0

        clock.wall += 577
        clock.monotonic += 577
        gate.run(request)
        request.assert_called_once_with()
    finally:
        store.close()
