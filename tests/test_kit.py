"""mnemo_plugin.kit: helpers for tools that keep data, rate limits or background jobs, and Context.owner."""
import threading

import pytest

from conftest import make_cfg
from mnemo_plugin import kit
from mnemo_plugin.registry import Context, ToolError


def test_json_store_atomic_backup_and_failed_update(tmp_path):
    s = kit.JsonStore(tmp_path / "a.json", backup_dir=tmp_path / "b", keep=2)
    with s.update() as d:
        d["x"] = 1
    with pytest.raises(RuntimeError):
        with s.update() as d:
            d["x"] = 2
            raise RuntimeError
    assert s.load()["x"] == 1
    for _ in range(4):
        s.backup()
    assert len(list((tmp_path / "b").iterdir())) == 2
    (tmp_path / "a.json").write_text("{nope")
    with pytest.raises(ToolError):
        s.load()


def test_daily_limit(tmp_path):
    lim = kit.DailyLimit(kit.JsonStore(tmp_path / "l.json"))
    assert lim.take("w", 2) == 1 and lim.take("w", 2) == 2
    with pytest.raises(ToolError):
        lim.take("w", 2)
    lim.give_back("w")
    assert lim.take("w", 2) == 2
    with pytest.raises(ToolError):
        lim.take("never", 0)


def test_background_runs_only_when_enabled_and_stops(tmp_path):
    ran = threading.Event()

    @kit.background("t_job", lambda cfg: cfg.owner_mode == "chat")
    def job(cfg, stop):
        ran.set()
        stop.wait(30)

    assert "t_job" not in kit.start_background(make_cfg())
    names = kit.start_background(make_cfg(OWNER_MODE="chat"))
    assert "t_job" in names and ran.wait(2)
    kit.stop_background()
    assert not kit._JOBS["t_job"].thread.is_alive()
    kit._JOBS.pop("t_job")


def test_owner_modes():
    assert Context(config=make_cfg(), chat=-9).owner == "me"
    assert Context(config=make_cfg(OWNER_MODE="chat"), chat=-9).owner == "chat:-9"
    assert make_cfg(OWNER_MODE="x").validate()


