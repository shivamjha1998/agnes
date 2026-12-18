import httpx
import pytest

from agnes.config import PowerConfig
from agnes.power import Activity, AlwaysOn, Governor, parse_vllm_metrics

# Trimmed from the real qwen vLLM server's /metrics page.
METRICS = """\
# HELP vllm:num_requests_running Number of requests currently running on GPU.
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{engine="0",model_name="qwen3.8-27b"} 1.0
vllm:num_requests_waiting{engine="0",model_name="qwen3.8-27b"} 2.0
vllm:num_requests_waiting_by_reason{engine="0",model_name="qwen3.8-27b",reason="capacity"} 2.0
vllm:prompt_tokens_total{engine="0",model_name="qwen3.8-27b"} 180.0
vllm:generation_tokens_total{engine="0",model_name="qwen3.8-27b"} 771.0
vllm:request_success_total{engine="0",finished_reason="stop",model_name="qwen3.8-27b"} 2.0
vllm:request_success_total{engine="0",finished_reason="length",model_name="qwen3.8-27b"} 2.0
vllm:kv_cache_usage_perc{engine="0",model_name="qwen3.8-27b"} 0.31
python_gc_objects_collected_total{generation="0"} 12345.0
"""

IDLE = Activity(model="qwen", in_flight=0, work_done=100)
WORKING = Activity(model="qwen", in_flight=1, work_done=100)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeSwitch:
    model = "agnes-model"

    def __init__(self, on=False):
        self.loaded = on
        self.log = []
        self.fail = False

    async def is_on(self):
        if self.fail:
            raise httpx.ConnectError("ollama is down")
        return self.loaded

    async def on(self):
        self.loaded = True
        self.log.append("on")

    async def off(self):
        self.loaded = False
        self.log.append("off")


class FakeWatcher:
    def __init__(self):
        self.next = IDLE

    async def sample(self):
        return self.next


@pytest.fixture
def rig():
    clock, switch, watcher = Clock(), FakeSwitch(), FakeWatcher()

    async def sleep(seconds):
        clock.now += seconds

    governor = Governor(PowerConfig(idle_seconds=120, finish_seconds=60), switch, watcher, clock=clock, sleep=sleep)
    return governor, switch, watcher, clock


def test_metrics_are_boiled_down_to_in_flight_and_work_done():
    activity = parse_vllm_metrics(METRICS)
    assert activity.model == "qwen3.8-27b"
    assert activity.in_flight == 3.0  # running + waiting; the by_reason breakdown isn't double-counted
    assert activity.work_done == 180 + 771 + 2 + 2


def test_an_empty_metrics_page_reads_as_idle():
    assert parse_vllm_metrics("") == Activity(model=None, in_flight=0, work_done=0)


async def test_agnes_wakes_at_startup_when_the_other_model_is_idle(rig):
    governor, switch, _, _ = rig
    assert governor.can_chat() is False  # nothing is known before the first reading
    await governor.tick()
    assert switch.log == ["on"]
    assert governor.can_chat() is True


async def test_agnes_powers_off_as_soon_as_the_other_model_is_used(rig):
    governor, switch, watcher, _ = rig
    await governor.tick()
    watcher.next = WORKING
    await governor.tick()
    assert switch.log == ["on", "off"]
    assert governor.state == "asleep"
    assert governor.can_chat() is False


async def test_a_request_that_came_and_went_between_polls_still_counts_as_use(rig):
    governor, switch, watcher, _ = rig
    await governor.tick()
    watcher.next = Activity(model="qwen", in_flight=0, work_done=250)  # nothing running now, but work was done
    await governor.tick()
    assert switch.log == ["on", "off"]


async def test_agnes_stays_off_until_the_other_model_has_been_quiet_long_enough(rig):
    governor, switch, watcher, clock = rig
    watcher.next = WORKING
    await governor.tick()
    assert governor.state == "asleep"

    watcher.next = IDLE
    clock.now += 119
    await governor.tick()
    assert governor.state == "asleep"
    assert governor.status()["wakes_in"] == 1

    clock.now += 1
    await governor.tick()
    assert switch.log == ["on"]
    assert governor.state == "awake"


async def test_continued_use_keeps_pushing_the_wake_up_back(rig):
    governor, switch, watcher, clock = rig
    watcher.next = WORKING
    await governor.tick()
    watcher.next = IDLE
    clock.now += 100
    await governor.tick()
    watcher.next = Activity(model="qwen", in_flight=0, work_done=300)  # used again
    await governor.tick()
    watcher.next = Activity(model="qwen", in_flight=0, work_done=300)
    clock.now += 100  # 200 s since the first use, but only 100 s since the last
    await governor.tick()
    assert switch.log == []
    assert governor.state == "asleep"


async def test_if_the_other_server_is_not_running_agnes_has_the_machine(rig):
    governor, switch, watcher, _ = rig
    watcher.next = None
    await governor.tick()
    assert governor.state == "awake"
    assert governor.status()["other_model"]["running"] is False


async def test_a_reply_in_progress_is_allowed_to_finish_before_powering_off(rig):
    governor, switch, watcher, clock = rig
    await governor.tick()
    reply = governor.chatting()
    reply.__enter__()
    watcher.next = WORKING

    states = []

    async def sleep(seconds):
        states.append((governor.state, governor.can_chat(), switch.loaded))
        clock.now += seconds
        if len(states) == 3:
            reply.__exit__(None, None, None)  # the reply ends

    governor._sleep = sleep
    await governor.tick()

    assert states[0] == ("yielding", False, True)  # no new chats, model still loaded
    assert len(states) == 3
    assert switch.log == ["on", "off"]


async def test_a_reply_that_never_ends_cannot_hold_the_machine_forever(rig):
    governor, switch, watcher, clock = rig
    await governor.tick()
    governor.active = 1
    watcher.next = WORKING
    started = clock.now
    await governor.tick()
    assert switch.log == ["on", "off"]
    assert 60 <= clock.now - started < 61


async def test_mode_on_keeps_agnes_awake_while_the_other_model_works(rig):
    governor, switch, watcher, _ = rig
    watcher.next = WORKING
    governor.set_mode("on")
    await governor.tick()
    assert governor.state == "awake"
    governor.set_mode("auto")
    await governor.tick()
    assert governor.state == "asleep"


async def test_mode_off_keeps_agnes_asleep_while_the_other_model_is_idle(rig):
    governor, switch, _, _ = rig
    await governor.tick()
    governor.set_mode("off")
    await governor.tick()
    assert switch.log == ["on", "off"]
    assert governor.state == "asleep"
    assert governor.status()["wakes_in"] is None


async def test_an_unknown_mode_is_rejected(rig):
    with pytest.raises(ValueError):
        rig[0].set_mode("turbo")


async def test_when_her_own_model_server_is_down_she_says_so_and_recovers(rig):
    governor, switch, _, _ = rig
    switch.fail = True
    await governor.tick()
    assert governor.state == "unavailable"
    assert "ollama is down" in governor.status()["error"]
    assert governor.can_chat() is False

    switch.fail = False
    await governor.tick()
    assert governor.state == "awake"
    assert governor.status()["error"] is None


async def test_status_reports_the_other_model(rig):
    governor, _, watcher, clock = rig
    watcher.next = WORKING
    await governor.tick()
    clock.now += 30
    status = governor.status()
    assert status["state"] == "asleep"
    assert status["mode"] == "auto"
    assert status["other_model"] == {"name": "qwen", "running": True, "busy": True, "quiet_for": 30}


def test_always_on_is_always_awake_and_refuses_mode_changes():
    governor = AlwaysOn()
    assert governor.can_chat() is True
    with governor.chatting():
        pass
    with pytest.raises(ValueError):
        governor.set_mode("off")
