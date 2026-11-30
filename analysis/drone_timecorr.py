#!/usr/bin/env python3
"""Drone camera: estimated capture time for every SSL-Vision frame (dji-relay spec 10.2).

For one vision_logger session and the drone's camera_id: fits the phone clock to
the PC clock from the clock beacons (E7), matches each SSL-Vision frame to the
injected live frame (E10, by t_capture_camera), and writes
derived/drone_frames_<session>.parquet with t_capture and t_capture_est per
frame_number, plus a diagnostic figure. Logic lives in drone_time.py.

Run:  .venv/bin/python analysis/drone_timecorr.py --list
      .venv/bin/python analysis/drone_timecorr.py --session 14:10 [--camera 0]
"""
from __future__ import annotations

import argparse
import os

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

import common as C
import drone_time as D


def pct(x, ps=(5, 50, 95, 99)) -> str:
    x = np.asarray(x, float)
    x = x[np.isfinite(x)]
    if x.size == 0:
        return "-"
    return " ".join(f"p{p}={np.percentile(x, p):.2f}" for p in ps) + f" max={x.max():.2f}"


def report(frames, fits) -> None:
    print("\n=== phone clock -> PC clock (beacon lower envelope, E7) ===")
    for ps, f in fits.items():
        print(f"  {ps}: {f['n']} beacons over {f['duration_s']/60:.1f} min, {f['missing']} missing; "
              f"drift {f['drift_ppm']:+.3f} ppm; envelope residual from the line max {f['resid_max_ms']:.2f} ms "
              f"(sd {f['resid_sd_ms']:.2f}); after the {D.LOCAL_FIT_S:.0f} s local fit p95 {f['local_p95_ms']:.2f}, "
              f"max {f['local_max_ms']:.2f} ms (leave-one-out)")

    n = len(frames)
    by = frames["match"].value_counts(dropna=False)
    print("\n=== SSL-Vision frame -> injected live frame (E10) ===")
    print(f"  frames with detections: {n}")
    for k in ("tcam", "time", None):
        c = int(by.get(k, 0)) if k is not None else int(frames["match"].isna().sum())
        print(f"    matched by {k or 'none':5s}: {c} ({100*c/n:.2f} %)")
    t = frames[frames["match"] == "tcam"]
    if len(t):
        agree = 100 * t["time_match_agrees"].mean()
        print(f"  time match picks the same frame as t_capture_camera: {agree:.2f} %")
        print(f"  |inject_wall - t_capture_camera - offset| (ms): {pct(t['tcam_resid_ms'].abs(), (50, 95, 99))}")
        print(f"  injection pipelines seen: {t['tcam_epoch'].nunique()}")
    print(f"  t_capture - inject_wall (ms): {pct(frames['lag_ms'])}")

    est = frames["t_capture_est"].to_numpy(float)
    ok = np.isfinite(est)
    if ok.any():
        dt = (frames["t_capture"].to_numpy(float)[ok] - est[ok]) * 1e3
        med = np.median(dt)
        print("\n=== jitter removed by the correction (10.2 step 3) ===")
        print(f"  t_capture - t_capture_est: median {med:.1f} ms; minus median: "
              f"{pct(dt - med)}; sd {np.std(dt):.2f} ms")


def make_plot(frames, fits, title, out) -> None:
    fig, axes = plt.subplots(1, 3, figsize=(16, 4.5))
    ax = axes[0]
    for ps, f in fits.items():
        ax.plot(f["env_t"] / 60, f["env_resid"], ".", ms=3, label=ps)
        ax.plot(f["corr_t"] / 60, f["corr_ms"], "-", lw=0.8)
    ax.axhline(2, color="r", lw=0.8, ls="--")
    ax.axhline(-2, color="r", lw=0.8, ls="--")
    ax.set(xlabel="min since first beacon", ylabel="ms",
           title="Clock: envelope − line (dots) and local fit (line)")
    ax.legend(fontsize=7)
    lag = frames["lag_ms"].dropna()
    axes[1].hist(lag, bins=np.arange(0, min(lag.max(), 60) + 1, 0.5))
    axes[1].set(xlabel="ms", ylabel="frames", title="t_capture − inject_wall (E10)")
    est = frames["t_capture_est"].to_numpy(float)
    ok = np.isfinite(est)
    if ok.any():
        dt = (frames["t_capture"].to_numpy(float)[ok] - est[ok]) * 1e3
        dt -= np.median(dt)
        axes[2].hist(dt, bins=np.arange(np.percentile(dt, 0.5), np.percentile(dt, 99.5) + 1, 1))
    axes[2].set(xlabel="ms (minus median)", ylabel="frames",
                title="t_capture − t_capture_est: jitter removed")
    fig.suptitle(title)
    fig.tight_layout()
    fig.savefig(out, dpi=110)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--session", help="vision capture_session (substring, e.g. 14:10)")
    ap.add_argument("--camera", type=int, default=int(os.getenv("ANALYSIS_DRONE_CAMERA_ID", "0")),
                    help="the drone's SSL-Vision camera_id (default ANALYSIS_DRONE_CAMERA_ID or 0)")
    ap.add_argument("--list", action="store_true", help="list vision sessions")
    args = ap.parse_args()

    engine = C.make_engine()
    if args.list or not args.session:
        print(D.list_vision_sessions(engine).to_string(index=False))
        return
    session = D.resolve_vision_session(engine, args.session)
    frames, fits = D.correct_session(engine, session, args.camera)
    print(f"vision session {session}, camera {args.camera}")
    report(frames, fits)

    tag = str(session).replace(" ", "_").replace(":", "")
    C.DERIVED.mkdir(parents=True, exist_ok=True)
    C.FIGDIR.mkdir(parents=True, exist_ok=True)
    out = C.DERIVED / f"drone_frames_{tag}.parquet"
    frames.to_parquet(out, index=False)
    fig = C.FIGDIR / f"drone_time_{tag}.png"
    make_plot(frames, fits, f"Drone camera {args.camera}, vision session {session}", fig)
    print(f"\nwrote {out.relative_to(C.REPO)} and {fig.relative_to(C.REPO)}")


if __name__ == "__main__":
    main()
