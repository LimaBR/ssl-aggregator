"""Drone live-video time chain (dji-relay spec 10.2).

Gives every SSL-Vision frame of the drone camera an estimated capture time on the
PC's epoch clock, to replace `t_capture` (the PC time at which SSL-Vision picked
up the injected frame, which carries the Wi-Fi and decoding jitter).

1. Phone clock -> PC clock, per phone session: the one-way clock beacons
   (`drone.clock_beacon`) give d = rx_kernel_ns - t_ph_ns. The lower envelope of d
   (minimum per window) is the minimal one-way delay; a robust line through it gives
   offset + drift.
2. Estimated capture time of a live frame: the phone callback time `t_rx_ns`
   (`drone.phone_frame`) mapped through step 1. Its constant offset to the real
   capture time (camera -> phone link + minimal network delay) remains and is
   absorbed by Stage 1.
3. Match each SSL-Vision frame to the injected live frame (`drone.live_frame`):
   by `t_capture_camera`, which is the injection pipeline's buffer timestamp (V18),
   with a constant offset to `inject_wall` per injection pipeline; or, for rows
   without it, by time (last injection at or before `t_capture`).
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from sqlalchemy import text

ENVELOPE_WIN_S = 10.0    # window of the lower envelope of the beacon delay
# The PC's CLOCK_REALTIME is not always linear against the phone's clock: while NTP is
# still converging (the first ~30-60 min after the PC boots), it bends by tens of ms
# (NFR5, F6: +-25 ms over 30 min). The line is refined by a local fit over windows of
# LOCAL_FIT_S around each envelope point (F6: p95 0.7 ms on that session, 0.6 ms on E7).
LOCAL_FIT_S = 60.0
TIME_MATCH_MAX_S = 0.1   # longest accepted t_capture - inject_wall for a time match
TCAM_MATCH_TOL_S = 0.005 # largest accepted |inject_wall - (t_capture_camera + offset)|
EPOCH_JUMP_S = 0.5       # jump of t_capture - t_capture_camera = injection pipeline rebuilt


# --------------------------------------------------------------------------- #
# Loaders
# --------------------------------------------------------------------------- #
def list_vision_sessions(engine) -> pd.DataFrame:
    return pd.read_sql(
        text("SELECT capture_session, camera_id, source, count(*) AS rows, "
             "count(t_capture_camera) AS with_tcam, "
             "to_timestamp(min(t_capture)) AS t0, to_timestamp(max(t_capture)) AS t1 "
             "FROM vision.robot_detection WHERE capture_session IS NOT NULL "
             "GROUP BY 1, 2, 3 ORDER BY 1, 2"),
        engine,
    )


def resolve_vision_session(engine, needle: str):
    s = list_vision_sessions(engine)
    if s.empty:
        raise SystemExit("no vision capture_session values found (sql/05 applied?)")
    m = s[s["capture_session"].astype(str).str.contains(needle)]["capture_session"].unique()
    if len(m) != 1:
        print(s.to_string(index=False))
        raise SystemExit(f"--session '{needle}' matched {len(m)} vision sessions; be specific")
    return m[0]


def load_vision_frames(engine, session, camera_id: int) -> pd.DataFrame:
    """One row per SSL-Vision frame of one camera with any detection (robot or ball)."""
    return pd.read_sql(
        text("SELECT frame_number, min(t_capture) AS t_capture, "
             "min(t_capture_camera) AS t_capture_camera FROM ("
             "  SELECT frame_number, t_capture, t_capture_camera FROM vision.robot_detection "
             "  WHERE capture_session = :s AND camera_id = :c "
             "  UNION ALL "
             "  SELECT frame_number, t_capture, t_capture_camera FROM vision.ball_detection "
             "  WHERE capture_session = :s AND camera_id = :c) v "
             "GROUP BY frame_number ORDER BY frame_number"),
        engine, params={"s": session, "c": camera_id},
    )


def load_injected_frames(engine, t0: float, t1: float) -> pd.DataFrame:
    """Injected live frames between two epoch times, with the phone callback time.

    live_frame and phone_frame are joined on (capture_session, segment, frame_idx)
    and, because frame_idx restarts when the app restarts within one drone_logger
    run, on rx_wall within 2 s as well.
    """
    df = pd.read_sql(
        text("SELECT l.capture_session AS drone_session, l.segment, l.frame_idx, "
             "extract(epoch FROM l.inject_wall) AS inject_wall, "
             "extract(epoch FROM l.rx_wall) AS rx_wall, "
             "p.phone_session, p.t_rx_ns "
             "FROM drone.live_frame l JOIN drone.phone_frame p "
             "  ON p.capture_session = l.capture_session AND p.segment = l.segment "
             "  AND p.frame_idx = l.frame_idx "
             "  AND p.rx_wall BETWEEN l.rx_wall - interval '2 s' AND l.rx_wall + interval '2 s' "
             "WHERE l.inject_wall BETWEEN to_timestamp(:t0) AND to_timestamp(:t1) "
             "ORDER BY l.inject_wall"),
        engine, params={"t0": t0, "t1": t1},
    )
    df["inject_wall"] = df["inject_wall"].astype(float)
    df["rx_wall"] = df["rx_wall"].astype(float)
    return df


def load_beacons(engine, phone_session: str) -> pd.DataFrame:
    return pd.read_sql(
        text("SELECT seq, t_ph_ns, rx_kernel_ns FROM drone.clock_beacon "
             "WHERE phone_session = :p ORDER BY id"),
        engine, params={"p": phone_session},
    )


# --------------------------------------------------------------------------- #
# Step 1: phone clock -> PC clock
# --------------------------------------------------------------------------- #
def fit_phone_clock(beacons: pd.DataFrame, win_s: float = ENVELOPE_WIN_S) -> dict:
    """Robust line through the lower envelope of d = rx_kernel_ns - t_ph_ns.

    Returns the map pc_ns = t_ph_ns + a_ns + b * (t_ph_ns - t0_ph_ns) and its
    diagnostics (E7: residual of the envelope against the line).
    """
    tph = beacons["t_ph_ns"].to_numpy(np.int64)
    d_ns = beacons["rx_kernel_ns"].to_numpy(np.int64) - tph
    t0, d0 = int(tph[0]), int(d_ns.min())
    t = (tph - t0) / 1e9                       # s since the first beacon
    d = (d_ns - d0) / 1e6                      # ms above the smallest delay
    seq = beacons["seq"].to_numpy()
    out = {"t0_ph_ns": t0, "n": len(tph), "duration_s": float(t[-1]),
           "missing": int(np.clip(np.diff(seq) - 1, 0, None).sum())}
    edges = np.arange(0.0, t[-1] + win_s, win_s)
    idx = np.digitize(t, edges) - 1
    tw, dw = [], []
    for k in range(len(edges) - 1):
        m = idx == k
        if m.sum() >= 3:
            j = np.argmin(d[m])
            tw.append(t[m][j])
            dw.append(d[m][j])
    tw, dw = np.asarray(tw), np.asarray(dw)
    if len(tw) < 3:
        raise ValueError(f"too few beacons for a fit ({len(tph)} over {t[-1]:.0f} s)")
    keep = np.ones(len(tw), bool)
    for _ in range(5):  # drop envelope points far above the line (delayed windows)
        b, a = np.polyfit(tw[keep], dw[keep], 1)
        r = dw - (a + b * tw)
        mad = 1.4826 * np.median(np.abs(r[keep] - np.median(r[keep])))
        keep = np.abs(r) < max(3 * mad, 0.3)
    b, a = np.polyfit(tw[keep], dw[keep], 1)
    r = dw - (a + b * tw)
    # Local refinement of the line (see LOCAL_FIT_S): the correction at each envelope
    # point, and its leave-one-out residuals as the quality figure.
    corr, ok = _local_fit(tw, r, LOCAL_FIT_S / 2)
    loo, _ = _local_fit(tw, r, LOCAL_FIT_S / 2, leave_one_out=True)
    loo_r = (r - loo)[ok & np.isfinite(loo)]
    out.update(
        a_ns=d0 + a * 1e6, drift_ppm=b * 1e3,
        env_t=tw, env_d=dw, env_resid=r, env_keep=keep,
        resid_max_ms=float(np.abs(r[keep]).max()), resid_sd_ms=float(r[keep].std()),
        corr_t=tw, corr_ms=corr,
        local_p95_ms=float(np.percentile(np.abs(loo_r), 95)) if loo_r.size else float("nan"),
        local_max_ms=float(np.abs(loo_r).max()) if loo_r.size else float("nan"),
        above_env_ms=d - (a + b * t) - np.interp(t, tw, corr),
    )
    return out


def _local_fit(t: np.ndarray, r: np.ndarray, half_s: float, leave_one_out: bool = False):
    """Robust local line through (t, r) within +-half_s of each point, evaluated there.

    Envelope points well above their neighbours are windows where every beacon was
    delayed: they are left out of the fits (one-sided, as in fit_phone_clock). Returns
    the fitted values and a mask of the points that were not left out."""
    fitted = np.full(len(t), np.nan)
    kept = np.ones(len(t), bool)
    for i in range(len(t)):
        m = np.abs(t - t[i]) <= half_s
        if leave_one_out:
            m[i] = False
        tt, rr = t[m], r[m]
        if len(tt) < 3:
            continue
        for _ in range(3):
            bb, aa = np.polyfit(tt, rr, 1)
            res = rr - (aa + bb * tt)
            mad = 1.4826 * np.median(np.abs(res - np.median(res)))
            good = res < max(3 * mad, 0.3)
            if good.all() or good.sum() < 3:
                break
            tt, rr = tt[good], rr[good]
        fitted[i] = aa + bb * t[i]
    if not leave_one_out:
        kept = (r - fitted) < 0.3 + 3 * np.nanmedian(np.abs(r - fitted)) * 1.4826
        fitted = np.where(np.isfinite(fitted), fitted, np.interp(t, t[np.isfinite(fitted)], fitted[np.isfinite(fitted)]))
    return fitted, kept


def phone_to_pc(fit: dict, t_ph_ns) -> np.ndarray:
    """Phone elapsedRealtime (ns) -> PC epoch time (s), minimal one-way delay included.

    The line plus the local correction (LOCAL_FIT_S), interpolated between envelope
    points (held constant before the first and after the last)."""
    t = np.asarray(t_ph_ns, dtype=np.int64) - fit["t0_ph_ns"]
    line = (fit["t0_ph_ns"] + fit["a_ns"]) / 1e9 + t / 1e9 * (1 + fit["drift_ppm"] * 1e-6)
    return line + np.interp(t / 1e9, fit["corr_t"], fit["corr_ms"]) / 1e3


# --------------------------------------------------------------------------- #
# Step 3: SSL-Vision frame -> injected live frame
# --------------------------------------------------------------------------- #
def _tcam_epochs(t_capture: np.ndarray, tcam: np.ndarray) -> np.ndarray:
    """Label runs of one injection pipeline: t_capture - tcam is constant within one."""
    k = t_capture - tcam
    brk = np.zeros(len(k), bool)
    brk[1:] = (np.abs(np.diff(k)) > EPOCH_JUMP_S) | (np.diff(tcam) < 0)
    return np.cumsum(brk)


def match_frames(vision: pd.DataFrame, injected: pd.DataFrame) -> pd.DataFrame:
    """Add the matched injected frame to every SSL-Vision frame.

    Columns added: match ('tcam', 'time' or None), inj (row in `injected`),
    lag_ms (t_capture - inject_wall), tcam_epoch, tcam_resid_ms.
    """
    v = vision.copy()
    iw = injected["inject_wall"].to_numpy()
    tc = v["t_capture"].to_numpy(float)
    tcam = v["t_capture_camera"].to_numpy(float) / 1e9   # V4L: ns

    j = np.searchsorted(iw, tc, side="right") - 1
    lag = np.where(j >= 0, tc - iw[np.clip(j, 0, None)], np.inf)
    time_ok = (j >= 0) & (lag < TIME_MATCH_MAX_S)

    inj = np.where(time_ok, j, -1)
    match = np.where(time_ok, "time", None).astype(object)
    epoch = np.full(len(v), -1)
    resid = np.full(len(v), np.nan)
    has = ~np.isnan(tcam)
    if has.any():
        ep = _tcam_epochs(tc[has], tcam[has])
        epoch[has] = ep
        hi = np.flatnonzero(has)
        for e in np.unique(ep):
            rows = hi[ep == e]
            ref = rows[time_ok[rows]]
            if len(ref) == 0:
                continue
            off = np.median(iw[j[ref]] - tcam[ref])
            target = tcam[rows] + off
            k = np.clip(np.searchsorted(iw, target), 1, len(iw) - 1)
            k = np.where(np.abs(iw[k - 1] - target) <= np.abs(iw[k] - target), k - 1, k)
            r = iw[k] - target
            ok = np.abs(r) < TCAM_MATCH_TOL_S
            inj[rows[ok]] = k[ok]
            match[rows[ok]] = "tcam"
            resid[rows] = r * 1e3
    v["match"] = match
    v["inj"] = inj
    v["tcam_epoch"] = epoch
    v["tcam_resid_ms"] = resid
    m = inj >= 0
    v["lag_ms"] = np.nan
    v.loc[m, "lag_ms"] = (tc[m] - iw[inj[m]]) * 1e3
    v["time_match_agrees"] = np.where(m & time_ok, inj == j, False)
    return v


# --------------------------------------------------------------------------- #
# Whole chain
# --------------------------------------------------------------------------- #
def correct_session(engine, session, camera_id: int) -> tuple[pd.DataFrame, dict]:
    """Estimated capture time for every SSL-Vision frame of the drone camera.

    Returns (frames, clock_fits). frames has t_capture (SSL-Vision), t_capture_est
    (phone callback time on the PC clock; NaN if unmatched), the match details, and
    the live frame's identity (drone_session, phone_session, segment, frame_idx).
    """
    vision = load_vision_frames(engine, session, camera_id)
    if vision.empty:
        raise SystemExit(f"no detections for camera {camera_id} in vision session {session}")
    t0, t1 = vision["t_capture"].min(), vision["t_capture"].max()
    injected = load_injected_frames(engine, t0 - 5.0, t1 + 5.0)
    if injected.empty:
        raise SystemExit("no injected drone frames overlap this vision session")
    fits = {ps: fit_phone_clock(load_beacons(engine, ps))
            for ps in injected["phone_session"].unique()}

    v = match_frames(vision, injected)
    m = v["inj"].to_numpy() >= 0
    cols = ["drone_session", "phone_session", "segment", "frame_idx", "inject_wall", "rx_wall", "t_rx_ns"]
    # injected has a RangeIndex: inj = -1 (unmatched) gives an all-NaN row
    part = injected[cols].reindex(v["inj"].to_numpy()).reset_index(drop=True)
    v = pd.concat([v.reset_index(drop=True), part], axis=1)
    v["t_capture_est"] = np.nan
    for ps, fit in fits.items():
        sel = m & (v["phone_session"] == ps).to_numpy()
        v.loc[sel, "t_capture_est"] = phone_to_pc(fit, v.loc[sel, "t_rx_ns"].astype(np.int64))
    return v.drop(columns=["inj"]), fits


# --------------------------------------------------------------------------- #
# Replay: 4K file time map (spec 10.3)
# --------------------------------------------------------------------------- #
# The aircraft splits one recording into files of about 3.76 GB (FAT32 limit) with
# no frame lost between them, so a recording is one continuous file timeline.
# That timeline does not run at the container rate: in E3 it ran 2717 ppm slow
# against the PC clock, constant over 10 min (about 60.10 real fps for a 60000/1001
# container). The map
#     t_pc = t_start + s * F,   F = file time since the start of the recording,
# takes t_start = record_started (phone clock -> PC clock) + V17 and the E3 scale s.
# Both were measured with a blinking LED seen in the 4K files and the live video.
# The media_file events are only a check: they arrive 3-131 ms after their file
# ends, less for later files, which biases a rate fitted to them (by 250 ppm in E3).
V17_S = 0.122                # first 4K frame - record_started, live-frame time base (E3)
FILE_SCALE_E3 = 1 - 2717e-6  # real s per file s (E3)
MEDIA_DELAY_OK_MS = (0.0, 300.0)  # expected media_file delay; outside = missing or wrong file
INT32 = 2 ** 32


def load_recordings(engine, capture_session) -> pd.DataFrame:
    """Recording events of one drone capture_session, in arrival order."""
    return pd.read_sql(
        text("SELECT id, type AS event, phone_session, t_ph_ns, payload "
             "FROM drone.event WHERE capture_session = :c AND type IN "
             "('record_start_requested', 'record_started', 'media_file', 'record_stopped') "
             "ORDER BY id"),
        engine, params={"c": capture_session},
    )


def list_recording_sessions(engine) -> pd.DataFrame:
    return pd.read_sql(
        text("SELECT capture_session, phone_session, "
             "count(*) FILTER (WHERE type = 'record_started') AS recordings, "
             "count(*) FILTER (WHERE type = 'media_file') AS files, "
             "min(rx_wall) AS first_event FROM drone.event "
             "WHERE type IN ('record_started', 'media_file') "
             "GROUP BY 1, 2 ORDER BY 1"),
        engine,
    )


def resolve_drone_session(engine, needle: str):
    s = list_recording_sessions(engine)
    m = s[s["capture_session"].astype(str).str.contains(needle, regex=False)]["capture_session"].unique()
    if len(m) != 1:
        raise SystemExit(f"'{needle}' matches {len(m)} drone sessions with recordings:\n{s.to_string(index=False)}")
    return m[0]


def media_file_size(payload: dict) -> int:
    """KeyNewlyGeneratedMediaFile.FileSize is a signed 32-bit int: wraps above 2 GB.
    Files stay below 4 GiB (FAT32), so adding 2^32 to a negative value is exact."""
    return int(payload["file"]["FileSize"]) % INT32


def media_file_hhmmss(payload: dict) -> str:
    """createTime of the file as HHmmss: the time in the DJI Fly transfer name
    (dji_fly_<yyyyMMdd>_<HHmmss>_<index>_<epoch ms>_video.mp4)."""
    c = payload["file"]["createTime"]
    return f"{int(c['hour']):02d}{int(c['minute']):02d}{int(c['second']):02d}"


def split_recordings(ev: pd.DataFrame) -> list[dict]:
    """One dict per record_started: its events up to the next record_started."""
    recs, cur = [], None
    for r in ev.itertuples():
        if r.event == "record_started":
            cur = {"phone_session": r.phone_session, "started_ns": int(r.t_ph_ns),
                   "requested_ns": None, "stopped_ns": None, "stop_requested": None, "media": []}
            prev = ev[(ev["id"] < r.id) & (ev["event"] == "record_start_requested")]
            if len(prev):
                cur["requested_ns"] = int(prev["t_ph_ns"].iloc[-1])
            recs.append(cur)
        elif cur is None:
            continue
        elif r.event == "media_file":
            cur["media"].append({"t_ph_ns": int(r.t_ph_ns), "size": media_file_size(r.payload),
                                 "hhmmss": media_file_hhmmss(r.payload)})
        elif r.event == "record_stopped" and cur["stopped_ns"] is None:
            cur["stopped_ns"] = int(r.t_ph_ns)
            cur["stop_requested"] = r.payload.get("requested")
    return recs


def probe_mp4(path) -> dict:
    """Presentation times of every frame of an MP4 (from the packets; no decoding)."""
    import json
    import subprocess
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name,profile,width,height,r_frame_rate,time_base:packet=pts",
         "-of", "json", str(path)], check=True, capture_output=True, text=True).stdout
    j = json.loads(out)
    st = j["streams"][0]
    num, den = (int(x) for x in st["time_base"].split("/"))
    pts = np.sort(np.array([int(p["pts"]) for p in j["packets"]], np.int64))
    t = (pts - pts[0]) * num / den
    fn, fd = (int(x) for x in st["r_frame_rate"].split("/"))
    frame_dur = fd / fn
    return {"codec": st["codec_name"], "profile": st.get("profile"), "w": st["width"],
            "h": st["height"], "fps": fn / fd, "t": t, "n": len(t),
            # duration = last frame start + one frame
            "duration": float(t[-1] + frame_dur)}


def match_mp4s(rec: dict, folder) -> list:
    """Path of each media_file of the recording in folder (by exact size, then the
    HHmmss in the name); None for a file not found."""
    from pathlib import Path
    files = list(Path(folder).glob("*.mp4")) + list(Path(folder).glob("*.MP4"))
    by_size: dict[int, list] = {}
    for f in files:
        by_size.setdefault(f.stat().st_size, []).append(f)
    out = []
    for m in rec["media"]:
        cands = by_size.get(m["size"], [])
        if len(cands) > 1:
            cands = [f for f in cands if f"_{m['hhmmss']}_" in f.name] or cands
        out.append(cands[0] if cands else None)
    return out


def fit_file_clock(rec: dict, fit: dict, durations: list[float]) -> dict:
    """t_pc = t_start + s * F for one recording (see the section comment).

    t_start = record_started + V17_S; s = FILE_SCALE_E3. Returns the map with the
    media_file delays it implies (a check that no file is missing) and, for
    comparison, the scale a line through the media_file arrivals would give."""
    t_start = float(phone_to_pc(fit, rec["started_ns"])) + V17_S
    f_end = np.cumsum(durations)
    t_mf = phone_to_pc(fit, np.array([m["t_ph_ns"] for m in rec["media"]], np.int64))
    s = FILE_SCALE_E3
    delay_ms = (t_mf - (t_start + s * f_end)) * 1e3
    lo, hi = MEDIA_DELAY_OK_MS
    media_ppm = (np.polyfit(f_end, t_mf, 1)[0] - 1) * 1e6 if len(f_end) >= 2 else None
    return {"t_start": t_start, "scale": s, "ppm": (s - 1) * 1e6, "source": "E3 constant",
            "f_end": f_end, "t_mf": t_mf, "delay_ms": delay_ms,
            "delay_ok": bool(((delay_ms >= lo) & (delay_ms <= hi)).all()),
            "media_fit_ppm": media_ppm}


# --------------------------------------------------------------------------- #
# Replay: LED check of the file time map against the live video
# --------------------------------------------------------------------------- #
LED_BRIGHT = 150         # a pixel is lit when its brightest channel exceeds this
LED_WIN_S = 10.0         # correlation window (live time)
LED_LAG_S = 0.5          # searched around the map's prediction
LED_LAG_STEP_S = 0.002
LED_MIN_CORR = 0.9


def led_signal(path, crop: tuple[int, int, int, int], scale: float = 1.0, hwaccel: str | None = None) -> np.ndarray:
    """Number of lit pixels in crop (x, y, w, h, in this file's pixels) for every
    decoded frame, in decoding output order. scale shrinks the crop before counting."""
    import subprocess
    x, y, w, h = crop
    ow, oh = max(1, round(w * scale)), max(1, round(h * scale))
    cmd = ["ffmpeg", "-nostdin", "-v", "error"]
    if hwaccel:
        cmd += ["-hwaccel", hwaccel]
    cmd += ["-i", str(path), "-vf", f"crop={w}:{h}:{x}:{y},scale={ow}:{oh}",
            "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    n = ow * oh * 3
    vals = []
    while True:
        b = p.stdout.read(n)
        if len(b) < n:
            break
        a = np.frombuffer(b, np.uint8).reshape(oh, ow, 3)
        vals.append(int((a.max(axis=2) > LED_BRIGHT).sum()))
    if p.wait() != 0:
        raise RuntimeError(f"ffmpeg failed on {path}")
    return np.asarray(vals, float)


def mkv_frame_times(path) -> np.ndarray:
    """Presentation time (s) of every frame of a live MKV, in decoding output order."""
    import subprocess
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "frame=pts_time", "-of", "csv=p=0", str(path)],
                         check=True, capture_output=True, text=True).stdout
    return np.array([float(v) for v in out.split()], float)


def load_live_stream_frames(engine, capture_session) -> pd.DataFrame:
    return pd.read_sql(
        text("SELECT ssrc, pts_ms, t_rx_ns, rx_wall FROM drone.live_frame "
             "WHERE capture_session = :c ORDER BY ssrc, pts_ms"),
        engine, params={"c": capture_session},
    )


def map_mkv_to_live(mkv_t: np.ndarray, pts_ms: np.ndarray, tol_ms: float = 5.0) -> np.ndarray:
    """Index into pts_ms (sorted) of each MKV frame, -1 if none within tol_ms.

    drone_logger's MKV keeps the RTP timestamps (pts_ms * 90) relative to its first
    frame, give or take the jitter buffer's skew (a few ms): the constant offset is
    the one that matches the most frames."""
    q = mkv_t * 1000.0
    head = q[: min(len(q), 2000)]
    best = (0.0, -1)
    for c in {float(p) - float(m) for p in pts_ms[:300] for m in q[:5]}:
        j = np.clip(np.searchsorted(pts_ms, head + c), 1, len(pts_ms) - 1)
        d = np.minimum(np.abs(pts_ms[j] - head - c), np.abs(pts_ms[j - 1] - head - c))
        hits = int((d <= 2.0).sum())
        if hits > best[1]:
            best = (c, hits)
    qq = q + best[0]
    j = np.clip(np.searchsorted(pts_ms, qq), 1, len(pts_ms) - 1)
    jj = np.where(np.abs(pts_ms[j] - qq) < np.abs(pts_ms[j - 1] - qq), j, j - 1)
    return np.where(np.abs(pts_ms[jj] - qq) <= tol_ms, jj, -1)


def led_offsets(t_live: np.ndarray, sig_live: np.ndarray, F: np.ndarray, sig_4k: np.ndarray,
                fmap: dict) -> pd.DataFrame:
    """Per window of live time, the lag d (s) that best aligns the 4K LED signal with
    the live one: the LED says the 4K frame at file time F was captured at
    t_start + s*F + d (live-frame time base). d = 0 means the map is exact."""
    def z(v):
        v = v - v.mean()
        sd = v.std()
        return v / sd if sd > 0 else v
    t0, s = fmap["t_start"], fmap["scale"]
    t_lo, t_hi = t0 + s * F[0] + LED_LAG_S, t0 + s * F[-1] - LED_LAG_S
    rows = []
    lags = np.arange(-LED_LAG_S, LED_LAG_S + 1e-9, LED_LAG_STEP_S)
    for a in np.arange(t_lo, t_hi - LED_WIN_S / 2, LED_WIN_S / 2):
        m = np.isfinite(t_live) & (t_live >= a) & (t_live < min(a + LED_WIN_S, t_hi))
        if m.sum() < 50 or sig_live[m].std() == 0:
            continue
        y = z(sig_live[m])
        best = None
        for d in lags:
            x = np.interp((t_live[m] - d - t0) / s, F, sig_4k)
            if x.std() == 0:
                continue
            r = float(np.mean(z(x) * y))
            if best is None or r > best[1]:
                best = (d, r)
        if best is not None:
            tc = float(np.median(t_live[m]))
            rows.append({"t_live": tc, "F": (tc - t0) / s, "d_ms": best[0] * 1e3, "corr": best[1]})
    return pd.DataFrame(rows)
