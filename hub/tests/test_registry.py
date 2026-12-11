"""The device registry: health polling and Desktop Commander's deviceId rule."""

import anyio
import pytest

from conftest import closed_port
from ubique_hub.agent_client import AgentClient
from ubique_hub.budget import Budget
from ubique_hub.config import Budgets
from ubique_hub.devices import Device
from ubique_hub.errors import DeviceSelectionError
from ubique_hub.registry import DeviceState, Registry

pytestmark = pytest.mark.anyio


def client_for(agent, device_id: str | None = None) -> AgentClient:
    device = Device(
        id=device_id or agent.device_id, name="n", os="linux", address=agent.host, port=agent.port, credential="c"
    )
    return AgentClient(device, agent.token_file.read_text().strip())


def offline_client(device_id: str) -> AgentClient:
    device = Device(id=device_id, name=device_id, os="macos", address="127.0.0.1", port=closed_port(), credential="c")
    return AgentClient(device, "x" * 64)


@pytest.fixture
async def make_registry():
    registries: list[Registry] = []

    def make(*clients: AgentClient, poll_interval_s: float = 30.0) -> Registry:
        registry = Registry(clients, poll_interval_s=poll_interval_s)
        registries.append(registry)
        return registry

    yield make
    for registry in registries:
        await registry.aclose()


@pytest.fixture(scope="module")
def second_agent(start_agent):
    return start_agent("second")


async def test_polling_records_what_the_agent_reports(make_registry, real_agent):
    registry = make_registry(client_for(real_agent))
    assert registry.status("test").state is DeviceState.UNKNOWN
    await registry.poll_once()
    status = registry.status("test")
    assert status.state is DeviceState.ONLINE and status.online
    assert status.os == "linux"
    assert status.arch and status.version
    assert status.boot_id and status.hostname and status.env_captured is True
    assert status.last_seen is not None and status.last_seen == status.last_checked
    assert status.error is None


async def test_an_unreachable_device_is_offline_with_the_reason(make_registry, real_agent):
    registry = make_registry(client_for(real_agent), offline_client("mac1"))
    await registry.poll_once()
    mac1 = registry.status("mac1")
    assert mac1.state is DeviceState.OFFLINE
    assert "cannot reach" in mac1.error
    assert mac1.last_seen is None and mac1.last_checked is not None


async def test_a_device_that_answers_with_another_identity_is_not_used(make_registry, real_agent):
    registry = make_registry(client_for(real_agent, device_id="impostor"))
    await registry.poll_once()
    status = registry.status("impostor")
    assert status.state is DeviceState.OFFLINE
    assert 'reports device id "test"' in status.error


async def test_omitted_device_id_works_when_exactly_one_device_is_online(make_registry, real_agent):
    registry = make_registry(offline_client("mac1"), client_for(real_agent))
    await registry.poll_once()
    assert registry.resolve(None).id == "test"
    assert registry.resolve("").id == "test"
    assert registry.resolve("test").id == "test"


async def test_omitted_device_id_is_refused_when_two_devices_are_online(make_registry, real_agent, second_agent):
    registry = make_registry(client_for(real_agent), client_for(second_agent))
    await registry.poll_once()
    with pytest.raises(DeviceSelectionError) as info:
        registry.resolve(None)
    message = str(info.value)
    assert "deviceId is required" in message
    assert "test (online)" in message and "second (online)" in message
    assert registry.resolve("second").id == "second"


async def test_no_device_online(make_registry):
    registry = make_registry(offline_client("mac1"), offline_client("mac2"))
    await registry.poll_once()
    with pytest.raises(DeviceSelectionError, match=r"No device is online\. Devices: mac1 \(offline\), mac2 \(offline\)"):
        registry.resolve(None)


async def test_an_unknown_device_lists_the_devices(make_registry, real_agent):
    registry = make_registry(client_for(real_agent), offline_client("mac1"))
    await registry.poll_once()
    with pytest.raises(DeviceSelectionError) as info:
        registry.resolve("nope")
    assert str(info.value).startswith('Unknown deviceId "nope". Devices: test (online), mac1 (offline).')
    assert "list_devices" in str(info.value)


async def test_an_offline_device_says_why_and_lists_the_devices(make_registry, real_agent):
    registry = make_registry(client_for(real_agent), offline_client("mac1"))
    await registry.poll_once()
    with pytest.raises(DeviceSelectionError) as info:
        registry.resolve("mac1")
    message = str(info.value)
    assert message.startswith('Device "mac1" is offline')
    assert "cannot reach" in message and "never answered" in message
    assert "Devices: test (online), mac1 (offline)" in message


async def test_a_device_not_polled_yet_is_unknown(make_registry, real_agent):
    registry = make_registry(client_for(real_agent))
    with pytest.raises(DeviceSelectionError, match='Device "test" has not been checked yet'):
        registry.resolve("test")


async def test_acquire_rechecks_a_named_device_before_refusing_it(make_registry, real_agent):
    registry = make_registry(client_for(real_agent), offline_client("mac1"))
    registry.mark_unreachable("test", "connection reset")
    assert registry.status("test").state is DeviceState.OFFLINE
    assert (await registry.acquire("test")).id == "test"
    with pytest.raises(DeviceSelectionError, match='"mac1" is offline'):
        await registry.acquire("mac1")


async def test_mark_unreachable_takes_a_device_offline_until_the_next_poll(make_registry, real_agent):
    registry = make_registry(client_for(real_agent))
    await registry.poll_once()
    registry.mark_unreachable("test", "connection reset")
    assert registry.status("test").error == "connection reset"
    with pytest.raises(DeviceSelectionError, match="No device is online"):
        registry.resolve(None)
    await registry.poll_once()
    assert registry.resolve(None).id == "test"


async def test_a_disabled_device_is_not_used(make_registry, start_agent):
    agent = start_agent("disabled")
    registry = make_registry(client_for(agent))
    await registry.client("disabled").shutdown(budget=_budget())
    await registry.poll_once()
    assert registry.status("disabled").state is DeviceState.DISABLED
    with pytest.raises(DeviceSelectionError, match="ubique-agent enable"):
        registry.resolve("disabled")


async def test_run_polls_every_interval(make_registry, real_agent):
    registry = make_registry(client_for(real_agent), poll_interval_s=0.05)
    async with anyio.create_task_group() as tg:
        tg.start_soon(registry.run)
        await anyio.sleep(0.3)
        first = registry.status("test").last_checked
        await anyio.sleep(0.2)
        tg.cancel_scope.cancel()
    assert first is not None
    assert registry.status("test").last_checked > first


async def test_statuses_keep_the_file_order(make_registry, real_agent):
    registry = make_registry(offline_client("mac1"), client_for(real_agent))
    assert [s.device.id for s in registry.statuses()] == ["mac1", "test"]
    assert [d.id for d in registry.devices] == ["mac1", "test"]


def _budget() -> Budget:
    return Budget.start(Budgets())
