from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock
from time import sleep
from unittest.mock import Mock

from wq_autoforge.engine.concurrency import SimulationGate
from wq_autoforge.engine.worker import AutoforgeWorker
from test_worker_and_daily_brief import root, seed


def test_pipeline_threads_overlap_llm_but_shared_gate_caps_remote_slots():
    max_slots = 2
    gate = SimulationGate(max_slots)
    barrier = Barrier(8)
    state_lock = Lock()
    llm_active = 0
    remote_active = 0
    max_llm = 0
    max_remote = 0

    def run_pipeline(_):
        nonlocal llm_active, remote_active, max_llm, max_remote
        with state_lock:
            llm_active += 1
            max_llm = max(max_llm, llm_active)
        barrier.wait(timeout=2)
        with state_lock:
            llm_active -= 1
        with gate.slot():
            with state_lock:
                remote_active += 1
                max_remote = max(max_remote, remote_active)
            sleep(0.03)
            with state_lock:
                remote_active -= 1

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(run_pipeline, range(8)))
    assert max_llm == 8
    assert max_remote == max_slots
    assert gate.active == 0


def test_unresolved_remote_batches_reduce_simulation_gate_capacity():
    assert AutoforgeWorker.pipeline_worker_limit(4) == 8
    assert AutoforgeWorker.pipeline_worker_limit(8) == 12
    gate = SimulationGate(4)
    gate.set_external_slots(3)
    assert gate.capacity == 1 and gate.available == 1


def test_background_refill_runs_while_seed_pipeline_stays_active(root, monkeypatch):
    worker = AutoforgeWorker(root, brain_factory=Mock(), notifier_factory=lambda _: Mock(),
                             sleep_fn=lambda _: None)
    seed(worker.store, "active")
    active_started = Event()
    active_release = Event()
    refill_started = Event()
    refill_release = Event()

    def active_cycle(*, skip_unresolved_check=False, allow_refill=True):
        assert skip_unresolved_check is True
        assert allow_refill is False
        worker.store.claim_next_pending_seed(("theme",))
        active_started.set()
        assert active_release.wait(2)
        return {"status": "IDLE"}

    def blocked_refill(*_, **__):
        refill_started.set()
        assert refill_release.wait(2)
        return {"status": "REPLENISHED", "added": 1}

    monkeypatch.setattr(worker, "_run_cycle", active_cycle)
    monkeypatch.setattr(worker.refiller, "maybe_refill", blocked_refill)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker.run_forever, 0.01)
        assert active_started.wait(2)
        assert refill_started.wait(2)
        assert running.done() is False
        worker.store.set_runtime_status("STOPPED")
        active_release.set()
        refill_release.set()
        running.result(timeout=3)
