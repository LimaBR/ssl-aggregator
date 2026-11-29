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
    out.update(
        a_ns=d0 + a * 1e6, drift_ppm=b * 1e3,
        env_t=tw, env_d=dw, env_resid=r, env_keep=keep,
        resid_max_ms=float(np.abs(r[keep]).max()), resid_sd_ms=float(r[keep].std()),
        above_env_ms=d - (a + b * t),
    )
    return out


def phone_to_pc(fit: dict, t_ph_ns) -> np.ndarray:
    """Phone elapsedRealtime (ns) -> PC epoch time (s), minimal one-way delay included."""
    t = np.asarray(t_ph_ns, dtype=np.int64) - fit["t0_ph_ns"]
    return (fit["t0_ph_ns"] + fit["a_ns"]) / 1e9 + t / 1e9 * (1 + fit["drift_ppm"] * 1e-6)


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
