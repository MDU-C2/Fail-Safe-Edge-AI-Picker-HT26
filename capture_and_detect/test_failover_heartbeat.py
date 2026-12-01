"""Served workers keep status fresh without a second execution scheduler."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import failover_workflow
from failover_coordinator import CoordinatorUnavailable
from failover_workflow import FailoverRunner


class StatusCoordinator:
    def __init__(self):
        self.condition = threading.Condition()
        self.run = {"id": "long-batch", "phase": "active"}
        self.heartbeats = []
        self.readers = []
        self.fail_refresh_once = False

    def heartbeat(self, run_id, status):
        with self.condition:
            name = threading.current_thread().name
            self.heartbeats.append((name, run_id, status))
            self.condition.notify_all()
            if self.fail_refresh_once and name == "picker-served-heartbeat":
                self.fail_refresh_once = False
                raise CoordinatorUnavailable("Synthetic status outage")

    def state(self):
        with self.condition:
            self.readers.append(threading.current_thread().name)
            return {"run": self.run}

    def await_status(self, predicate):
        with self.condition:
            assert self.condition.wait_for(lambda: predicate(self.heartbeats), timeout=3)


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setattr(failover_workflow, "HEARTBEAT_INTERVAL", 0.005)
    robot = Mock(dry_run=False)
    session = SimpleNamespace(robot=robot, left_only=False, home_after_cup=False,
                              between_cup_grid_check=True, _continuous_batch=False,
                              _activity_lock=threading.Lock(), capture=Mock())
    session.original_capture = session.capture
    coordinator = StatusCoordinator()
    runner = FailoverRunner(session, coordinator, role="secondary", state_dir=tmp_path, output=Mock())
    yield runner, coordinator, session, robot
    runner.close()


@pytest.mark.parametrize("role", ["secondary", "tertiary"])
@pytest.mark.parametrize("shutdown", ["stop", "close"])
def test_long_run_refreshes_active_status_without_reading_or_scheduling_work(worker, role, shutdown):
    runner, coordinator, session, robot = worker
    runner.role = role
    stop = threading.Event()
    entered, finish = threading.Event(), threading.Event()

    def long_run(run_id, *, stop_event):
        runner.run_id, runner.executing = run_id, True
        runner._heartbeat(run_id, "active")
        entered.set()
        assert finish.wait(3)

    runner._run_active = Mock(side_effect=long_run)
    served = threading.Thread(target=runner.serve, args=(stop,), name="served-worker")
    served.start()
    try:
        assert entered.wait(3)
        coordinator.await_status(lambda rows: sum(name == "picker-served-heartbeat" for name, *_ in rows) >= 3)
        assert coordinator.heartbeats[0] == ("served-worker", None, "armed")
        assert all((run_id, status) == ("long-batch", "active")
                   for name, run_id, status in coordinator.heartbeats if name == "picker-served-heartbeat")
        assert coordinator.readers == ["served-worker"]
        runner._run_active.assert_called_once_with("long-batch", stop_event=stop)
        session.original_capture.assert_not_called()
        assert robot.mock_calls == []

        if shutdown == "stop":
            stop.set()
        else:
            runner.close()
        runner._serve_heartbeat.join(timeout=3)
        assert not runner._serve_heartbeat.is_alive()
        snapshot = list(coordinator.heartbeats)
    finally:
        stop.set()
        finish.set()
        served.join(timeout=3)
    assert not served.is_alive()
    assert not runner.executing
    assert coordinator.heartbeats == snapshot
    assert robot.method_calls.count(("end_standby", (), {})) == 1
    assert robot.method_calls.count(("unbind_batch", (), {})) == 1


def test_refresh_outage_is_retried_without_restarting_active_work(worker):
    runner, coordinator, _session, robot = worker
    coordinator.fail_refresh_once = True
    stop, finish = threading.Event(), threading.Event()

    def long_run(run_id, *, stop_event):
        runner.run_id, runner.executing = run_id, True
        assert finish.wait(3)

    runner._run_active = Mock(side_effect=long_run)
    served = threading.Thread(target=runner.serve, args=(stop,))
    served.start()
    try:
        coordinator.await_status(lambda rows: sum(name == "picker-served-heartbeat" for name, *_ in rows) >= 3)
        assert not coordinator.fail_refresh_once
        runner._run_active.assert_called_once()
        assert robot.mock_calls == []
    finally:
        stop.set()
        finish.set()
        served.join(timeout=3)
    assert not served.is_alive() and not runner._serve_heartbeat.is_alive()


def test_completed_run_returns_to_armed_without_stale_run_id(worker):
    runner, coordinator, _session, _robot = worker
    stop, finish = threading.Event(), threading.Event()

    def long_run(run_id, *, stop_event):
        runner.run_id, runner.executing = run_id, True
        assert finish.wait(3)
        coordinator.run = None

    runner._run_active = Mock(side_effect=long_run)
    served = threading.Thread(target=runner.serve, args=(stop,), name="served-worker")
    served.start()
    try:
        coordinator.await_status(lambda rows: any(name == "picker-served-heartbeat" for name, *_ in rows))
        finish.set()
        coordinator.await_status(lambda rows: len([row for row in rows if row == ("served-worker", None, "armed")]) >= 2)
        assert coordinator.heartbeats[-1] == ("served-worker", None, "armed")
        assert not runner.executing
        runner._run_active.assert_called_once()
    finally:
        stop.set()
        finish.set()
        runner.close()
        served.join(timeout=3)
    assert not served.is_alive() and not runner._serve_heartbeat.is_alive()


@pytest.mark.parametrize("status", ["waiting", "configuration_mismatch"])
def test_inactive_refresh_preserves_standby_diagnostic_status(worker, status):
    runner, coordinator, _session, robot = worker
    stop, finish, observed = threading.Event(), threading.Event(), threading.Event()

    def waiting_run(run_id, *, stop_event):
        runner.run_id = run_id
        runner._heartbeat(run_id, status)
        observed.set()
        assert finish.wait(3)

    runner._run_active = Mock(side_effect=waiting_run)
    served = threading.Thread(target=runner.serve, args=(stop,), name="served-worker")
    served.start()
    try:
        assert observed.wait(3)
        # Wait across several actual refresh opportunities without speeding up
        # the serving thread or calling any scheduler from the heartbeat thread.
        assert not finish.wait(0.04)
        assert coordinator.heartbeats == [("served-worker", None, "armed"),
                                          ("served-worker", "long-batch", status)]
        assert robot.mock_calls == []
    finally:
        stop.set()
        finish.set()
        runner.close()
        served.join(timeout=3)
    assert not served.is_alive() and not runner._serve_heartbeat.is_alive()
