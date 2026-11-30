import asyncio
import math
import threading
import time

import cv2
import numpy as np
import pytest

from bridge import motion_script as m

FPS = 30
CELLS = m.GRID_ROWS * m.GRID_COLS


def _sine_motion(seconds=20, hz=1.0, amp=10.0, cells=(10, 11, 18, 19), noise=0.05):
    n = int(seconds * FPS)
    y = amp * np.sin(2 * np.pi * hz * np.arange(n) / FPS)
    motion = np.random.default_rng(1).normal(0, noise, (n, CELLS)).astype(np.float32)
    motion[1:, list(cells)] += np.diff(y)[:, None]
    return np.arange(n), motion


def _phase_ms(actions, hz=1.0):
    period = 1000 / hz
    highs = [a["at"] % period for a in actions[1:-1] if a["pos"] >= 70]
    lows = [a["at"] % period for a in actions[1:-1] if a["pos"] <= 30]
    return np.median(highs), np.median(lows), len(highs), len(lows)


def test_points_sit_on_tops_and_bottoms():
    frames, motion = _sine_motion()
    actions, strokes = m._motion_to_actions(frames, FPS, motion, 144)
    high, low, n_high, n_low = _phase_ms(actions)
    assert abs(high - 750) <= 34
    assert abs(low - 250) <= 34
    assert n_high >= 17 and n_low >= 17
    assert strokes >= 35


def test_invert_swaps_tops_and_bottoms():
    frames, motion = _sine_motion()
    actions, _ = m._motion_to_actions(frames, FPS, motion, 144, invert=True)
    high, low, _, _ = _phase_ms(actions)
    assert abs(high - 250) <= 34
    assert abs(low - 750) <= 34


def test_still_video_has_no_strokes():
    frames, motion = _sine_motion(amp=0.0)
    _, strokes = m._motion_to_actions(frames, FPS, motion, 144)
    assert strokes == 0


def test_actions_are_in_video_time_and_increasing():
    frames, motion = _sine_motion(seconds=10)
    actions, _ = m._motion_to_actions(frames + 300, FPS, motion, 144)
    assert actions[0]["at"] == 10000
    assert all(b["at"] > a["at"] for a, b in zip(actions, actions[1:]))
    assert all(0 <= a["pos"] <= 100 for a in actions)


@pytest.fixture
def moving_patch_video(tmp_path):
    path = str(tmp_path / "patch.avi")
    w, h = 160, 120
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"), FPS, (w, h))
    rng = np.random.default_rng(2)
    patch = rng.integers(0, 255, (40, 40, 3), dtype=np.uint8)
    for i in range(8 * FPS):
        frame = np.full((h, w, 3), 60, np.uint8)
        y = int(round(40 + 25 * math.sin(2 * math.pi * i / FPS)))
        frame[y : y + 40, 60:100] = patch
        writer.write(frame)
    writer.release()
    return path


def test_video_range_end_to_end(moving_patch_video):
    result = m._generate_sync(moving_patch_video, {"start": 2000, "end": 6500}, False, None, threading.Event())
    assert result["success"], result
    actions = result["actions"]
    assert actions[0]["at"] >= 2000 and actions[-1]["at"] <= 6500
    high, low, n_high, n_low = _phase_ms(actions)
    assert abs(high - 750) <= 40
    assert abs(low - 250) <= 40
    assert n_high >= 3 and n_low >= 3


def test_live_preview_points_match_the_final_points():
    frames, motion = _sine_motion(seconds=60)
    final, _ = m._motion_to_actions(frames, FPS, motion, 144)
    rows, diffs = list(motion), [0.0] * len(motion)
    got, after = [], -1
    for n in range(6 * FPS, len(rows) + 1, FPS // 2):
        points, after = m._preview_points(rows[:n], diffs[:n], 0, FPS, 144, False, after, 0, float("inf"))
        got += points
    ats = [a["at"] for a in got]
    assert ats == sorted(set(ats))
    final_ats = np.array([a["at"] for a in final if a["at"] <= ats[-1]])
    assert len(got) >= 0.95 * len(final_ats)
    assert all(np.min(np.abs(final_ats - at)) <= 1000 / FPS for at in ats)


def test_live_preview_respects_the_range():
    frames, motion = _sine_motion(seconds=30)
    points, _ = m._preview_points(list(motion), [0.0] * len(motion), 0, FPS, 144, False, -1, 5000, 15000)
    assert points and all(5000 <= a["at"] <= 15000 for a in points)


def test_progress_carries_time_and_live_points(monkeypatch):
    def fake(video_path, time_range, invert, progress_state, cancel_event):
        progress_state["at"] = 4000
        progress_state["points"].extend([{"at": 1000, "pos": 0}, {"at": 1500, "pos": 100}])
        time.sleep(1.2)
        return {"success": True, "actions": [], "stats": {}}

    monkeypatch.setattr(m, "_generate_sync", fake)

    async def collect():
        return [u async for u in m.generate_motion_script_with_progress("a.mp4")]

    updates = asyncio.run(collect())
    progress = [u for u in updates if u["type"] == "progress"]
    assert progress[0]["at"] == 4000
    assert [p for u in progress for p in u.get("points", [])] == [{"at": 1000, "pos": 0}, {"at": 1500, "pos": 100}]
    assert updates[-1]["type"] == "result"


def test_bad_range_is_rejected(moving_patch_video):
    assert not m._generate_sync(moving_patch_video, {"start": 3000}, False, None, threading.Event())["success"]
    assert not m._generate_sync(moving_patch_video, {"start": 3000, "end": 3000}, False, None, threading.Event())["success"]


def test_cancel_stops_the_job(moving_patch_video):
    stop = threading.Event()
    stop.set()
    assert m._generate_sync(moving_patch_video, None, False, None, stop).get("cancelled")


def test_cancelling_the_task_stops_only_its_own_job(monkeypatch):
    started = threading.Event()

    def slow(video_path, time_range, invert, progress_state, cancel_event):
        started.set()
        cancel_event.wait(5)
        return {"success": False, "cancelled": cancel_event.is_set()}

    monkeypatch.setattr(m, "_generate_sync", slow)

    async def main():
        mine, other = threading.Event(), threading.Event()

        async def drain():
            async for _ in m.generate_motion_script_with_progress("a.mp4", cancel_event=mine):
                pass

        task = asyncio.create_task(drain())
        await asyncio.get_running_loop().run_in_executor(None, started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return mine.is_set(), other.is_set()

    assert asyncio.run(main()) == (True, False)
