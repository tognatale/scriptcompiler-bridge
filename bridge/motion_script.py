import asyncio
import logging
import threading
import time

import cv2
import numpy as np
from scipy.signal import butter, filtfilt, find_peaks

from .config import HEAVY_EXECUTOR

logger = logging.getLogger(__name__)

ANALYSIS_WIDTH = 256
GRID_ROWS = 6
GRID_COLS = 8
BAND_HZ = (0.3, 6.0)
EDGE_MARGIN_MS = 1500
WINDOW_S = 4.0
RANGE_WINDOW_S = 4.0
CELL_ENERGY_SHARE = 0.6
CELL_MIN_CORR = 0.3
PROMINENCE_OF_RANGE = 0.1
MIN_RANGE_FRACTION = 0.004
MIN_STROKE_S = 0.15
PREVIEW_WINDOW_S = 30.0
PREVIEW_SETTLE_S = 4.0
PREVIEW_EVERY_S = 0.5


class _Cancelled(Exception):
    pass


def _zero_cuts(motion, diffs):
    typical = np.median(diffs[1:]) if len(diffs) > 1 else 0
    motion[diffs > max(20.0, 5 * typical)] = 0
    return motion


def _read_cell_motion(video_path, start_ms, end_ms, progress_state, cancel_event, on_chunk=None):
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise ValueError("Could not open video")
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if fps <= 0 or total <= 0:
            raise ValueError("Could not read video frame rate or length")

        first = max(0, int(start_ms * fps / 1000))
        last = total - 1 if end_ms is None else min(total - 1, int(np.ceil(end_ms * fps / 1000)))
        if last - first < fps:
            raise ValueError("Range is too short, use at least 1 second")
        if first > 0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, first)

        dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_ULTRAFAST)
        prev = None
        size = None
        rows = []
        diffs = []
        count = last - first + 1
        for i in range(count):
            if cancel_event.is_set():
                raise _Cancelled()
            ok, frame = cap.read()
            if not ok:
                break
            h, w = frame.shape[:2]
            if 1.95 * h <= w <= 2.05 * h:
                frame = frame[:, : w // 2]
                w //= 2
            if size is None:
                aw = ANALYSIS_WIDTH
                ah = max(GRID_ROWS * 4, int(round(h * aw / w / GRID_ROWS)) * GRID_ROWS)
                size = (aw - aw % GRID_COLS, ah)
            gray = cv2.cvtColor(cv2.resize(frame, size, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
            if prev is None:
                rows.append(np.zeros(GRID_ROWS * GRID_COLS, dtype=np.float32))
                diffs.append(0.0)
            else:
                dy = dis.calc(prev, gray, None)[..., 1]
                ch, cw = size[1] // GRID_ROWS, size[0] // GRID_COLS
                cells = dy[: ch * GRID_ROWS, : cw * GRID_COLS].reshape(GRID_ROWS, ch, GRID_COLS, cw)
                rows.append(np.median(cells, axis=(1, 3)).ravel().astype(np.float32))
                diffs.append(float(np.mean(cv2.absdiff(prev, gray))))
            prev = gray
            if progress_state is not None and i % 15 == 0:
                progress_state["percent"] = int(90 * i / count)
                progress_state["at"] = int(round((first + i) * 1000 / fps))
            if on_chunk is not None and i % 15 == 0:
                on_chunk(rows, diffs, first, fps, size[1])
        if len(rows) < 2:
            raise ValueError("Could not read frames from the video")

        motion = _zero_cuts(np.vstack(rows), np.array(diffs))
        frames = np.arange(first, first + len(rows))
        return frames, fps, motion, size[1]
    finally:
        cap.release()


def _bandpass(x, fps):
    lo, hi = BAND_HZ
    hi = min(hi, 0.45 * fps)
    b, a = butter(2, [lo, hi], btype="band", fs=fps)
    padlen = 3 * max(len(a), len(b))
    if len(x) <= padlen:
        return x - x.mean(axis=0)
    return filtfilt(b, a, x, axis=0)


def _combine_cells(disp, fps):
    n = len(disp)
    win = max(4, int(WINDOW_S * fps))
    hop = max(1, win // 4)
    out = np.zeros(n)
    weight = np.zeros(n)
    taper = np.hanning(win + 2)[1:-1]
    starts = list(range(0, max(1, n - win + 1), hop))
    if starts[-1] + win < n:
        starts.append(max(0, n - win))
    for s in starts:
        seg = disp[s : s + win]
        energy = seg.var(axis=0)
        best = int(np.argmax(energy))
        if energy[best] <= 0:
            continue
        ref = seg[:, best]
        corr = np.array([
            np.corrcoef(ref, seg[:, k])[0, 1] if energy[k] > 0 else 0.0 for k in range(seg.shape[1])
        ])
        pick = (energy >= CELL_ENERGY_SHARE * energy[best]) & (corr > CELL_MIN_CORR)
        w = energy * pick
        blended = seg @ w / w.sum()
        t = taper[: len(seg)]
        out[s : s + len(seg)] += blended * t
        weight[s : s + len(seg)] += t
    return np.divide(out, weight, out=np.zeros(n), where=weight > 1e-9)


def _local_range(signal, fps):
    n = len(signal)
    half = max(2, int(RANGE_WINDOW_S * fps / 2))
    centers = np.arange(0, n, max(1, int(fps / 4)))
    lo = np.array([np.percentile(signal[max(0, c - half) : c + half + 1], 5) for c in centers])
    hi = np.array([np.percentile(signal[max(0, c - half) : c + half + 1], 95) for c in centers])
    idx = np.arange(n)
    return np.interp(idx, centers, lo), np.interp(idx, centers, hi)


def _refine_peak(y, i):
    if 0 < i < len(y) - 1:
        d = y[i - 1] - 2 * y[i] + y[i + 1]
        if d != 0:
            return float(np.clip(0.5 * (y[i - 1] - y[i + 1]) / d, -0.5, 0.5))
    return 0.0


def _motion_to_actions(frames, fps, motion, height, invert=False):
    disp = _bandpass(np.cumsum(motion, axis=0), fps)
    signal = -_combine_cells(disp, fps)
    lo, hi = _local_range(signal, fps)
    span = hi - lo
    moving = span >= MIN_RANGE_FRACTION * height
    pos = np.where(moving, (signal - lo) / np.maximum(span, 1e-9) * 100, 50)
    pos = np.clip(pos, 0, 100)
    if invert:
        pos = 100 - pos

    prominence = np.maximum(PROMINENCE_OF_RANGE * span, MIN_RANGE_FRACTION * height)
    distance = max(1, int(MIN_STROKE_S * fps))
    tops, _ = find_peaks(signal, prominence=(prominence, None), distance=distance)
    bottoms, _ = find_peaks(-signal, prominence=(prominence, None), distance=distance)
    marks = sorted([(i, 1) for i in tops if moving[i]] + [(i, -1) for i in bottoms if moving[i]])

    kept = []
    for i, kind in marks:
        if kept and kept[-1][1] == kind:
            j = kept[-1][0]
            if kind * signal[i] > kind * signal[j]:
                kept[-1] = (i, kind)
            continue
        kept.append((i, kind))

    def at(i, frac=0.0):
        return int(round((frames[0] + i + frac) * 1000 / fps))

    actions = [{"at": at(0), "pos": int(round(pos[0]))}]
    for i, kind in kept:
        frac = _refine_peak(kind * signal, i)
        actions.append({"at": at(i, frac), "pos": int(round(pos[i]))})
    actions.append({"at": at(len(signal) - 1), "pos": int(round(pos[-1]))})

    deduped = []
    for a in actions:
        if deduped and a["at"] <= deduped[-1]["at"]:
            continue
        deduped.append(a)
    return deduped, len(kept)


def _preview_points(rows, diffs, first, fps, height, invert, after, lo, hi):
    n = len(rows)
    s = max(0, n - int(PREVIEW_WINDOW_S * fps))
    motion = _zero_cuts(np.vstack(rows[s:]), np.array(diffs[s:]))
    actions, _ = _motion_to_actions(np.arange(first + s, first + n), fps, motion, height, invert)
    settled = (first + n - 1) * 1000 / fps - PREVIEW_SETTLE_S * 1000
    floor = max(after, lo - 1, (first + s) * 1000 / fps + PREVIEW_SETTLE_S * 1000 if s else -1)
    return [a for a in actions if floor < a["at"] <= min(settled, hi)], max(after, settled)


def _generate_sync(video_path, time_range, invert, progress_state, cancel_event):
    started = time.time()
    start_ms = end_ms = None
    if time_range:
        try:
            start_ms = max(0, int(time_range["start"]))
            end_ms = int(time_range["end"])
        except (KeyError, TypeError, ValueError):
            return {"success": False, "error": "timeRange needs start and end in milliseconds"}
        if end_ms <= start_ms:
            return {"success": False, "error": "Range end must be after its start"}
    on_chunk = None
    if progress_state is not None:
        progress_state.setdefault("points", [])
        preview = {"after": -1, "last": 0.0}
        lo = 0 if start_ms is None else start_ms
        hi = float("inf") if end_ms is None else end_ms

        def on_chunk(rows, diffs, first, fps, height):
            now = time.monotonic()
            if now - preview["last"] < PREVIEW_EVERY_S or len(rows) < 6 * fps:
                return
            preview["last"] = now
            points, preview["after"] = _preview_points(rows, diffs, first, fps, height, invert, preview["after"], lo, hi)
            progress_state["points"].extend(points)

    try:
        frames, fps, motion, height = _read_cell_motion(
            video_path,
            0 if start_ms is None else max(0, start_ms - EDGE_MARGIN_MS),
            None if end_ms is None else end_ms + EDGE_MARGIN_MS,
            progress_state,
            cancel_event,
            on_chunk,
        )
        if progress_state is not None:
            progress_state["stage"] = "analyzing motion"
            progress_state["percent"] = 92
        actions, strokes = _motion_to_actions(frames, fps, motion, height, invert)
    except _Cancelled:
        return {"success": False, "cancelled": True, "error": "Cancelled by user"}
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.exception("Motion script failed")
        return {"success": False, "error": f"Motion script failed: {e}"}

    if time_range:
        actions = [a for a in actions if start_ms <= a["at"] <= end_ms]
    if strokes == 0 or len(actions) < 2:
        return {"success": False, "error": "No up and down motion found"}

    return {
        "success": True,
        "actions": actions,
        "stats": {
            "duration": actions[-1]["at"] - actions[0]["at"],
            "pointCount": len(actions),
            "framesAnalyzed": len(frames),
            "processingTime": round(time.time() - started, 1),
        },
    }


async def generate_motion_script_with_progress(video_path, time_range=None, invert=False, cancel_event=None):
    if not video_path:
        yield {"type": "result", "success": False, "error": "No video path provided"}
        return

    if cancel_event is None:
        cancel_event = threading.Event()
    loop = asyncio.get_running_loop()
    progress_state = {"percent": 0, "stage": "reading motion", "at": 0, "points": []}
    future = loop.run_in_executor(
        HEAVY_EXECUTOR, _generate_sync, video_path, time_range, invert, progress_state, cancel_event
    )

    last = None
    sent = 0
    try:
        while not future.done():
            await asyncio.sleep(0.5)
            if future.done():
                break
            points = progress_state["points"][sent:]
            sent += len(points)
            now = (progress_state["percent"], progress_state["stage"], progress_state["at"])
            if now != last or points:
                last = now
                update = {"type": "progress", "percent": now[0], "stage": now[1], "at": now[2]}
                if points:
                    update["points"] = points
                yield update
        result = await future
    finally:
        if not future.done():
            cancel_event.set()
    result["type"] = "result"
    yield result
