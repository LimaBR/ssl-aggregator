#!/usr/bin/env python3
"""Drone 4K files: PC time of every recorded frame (dji-relay spec 10.3).

For one drone capture_session: splits its recording events into recordings
(record_started ... record_stopped), finds each recording's MP4 files in --dir
(by the size in media_file, FileSize corrected for its 32-bit wrap), and maps file
time to the PC clock: t_pc = t_start + s * F, with t_start = record_started + V17
and the scale s measured in E3 (the file timeline runs 2717 ppm slow, so the
container frame rate cannot be used as it is). The media_file events check that
no file is missing. Every file of a recording is needed, since F runs across them.

--led-crop checks the map against a light that changes (a blinking LED) seen both
in the 4K files and in drone_logger's live MKV, and refines it when the LED covers
at least a minute. Decoding 4K is slow (about 4 min per 197 s file on the CPU);
the LED signals are cached in derived/led_cache/.

Writes derived/drone_file_frames_<session>.parquet and a figure in figures/.
Logic lives in drone_time.py.

Run:  .venv/bin/python analysis/drone_filetime.py --list
      .venv/bin/python analysis/drone_filetime.py --session 17:27 --dir ~/sessions/e3
      .venv/bin/python analysis/drone_filetime.py --session 17:27 --dir ~/sessions/e3 \\
          --led-crop 2040,300,660,660
"""
from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

import common as C
import drone_time as D

LED_REFINE_MIN_SPAN_S = 60.0   # file time the LED windows must span to refine the map
LED_REFINE_MIN_WINDOWS = 3


def session_tag(session) -> str:
    return str(session).replace(" ", "_").replace(":", "")


def live_dir_for(session) -> Path:
    """drone_logger's folder for a capture_session: <DRONE_OUTPUT_DIR>/<UTC start>/."""
    root = Path(os.getenv("DRONE_OUTPUT_DIR", "drone_sessions"))
    if not root.is_absolute():
        root = C.REPO / root
    ts = pd.Timestamp(session).tz_convert("UTC")
    return root / ts.strftime("%Y%m%dT%H%M%SZ")


def cached_led(path: Path, crop, scale: float, hwaccel) -> np.ndarray:
    key = "_".join(str(v) for v in crop) + f"_s{scale:g}"
    cache = C.DERIVED / "led_cache" / f"{path.stem}_{key}.npy"
    if cache.exists():
        return np.load(cache)
    print(f"  decoding {path.name} for the LED signal ...", flush=True)
    sig = D.led_signal(path, crop, scale, hwaccel)
    cache.parent.mkdir(parents=True, exist_ok=True)
    np.save(cache, sig)
    return sig


def live_led(engine, session, crop_4k, w4k: int, fit: dict, hwaccel) -> tuple[np.ndarray, np.ndarray]:
    """LED signal of the live MKVs with each frame's capture time estimate (PC clock)."""
    folder = live_dir_for(session)
    mkvs = sorted(folder.glob("video_live_*.mkv"))
    if not mkvs:
        raise SystemExit(f"--led-crop: no live MKV in {folder}")
    lf = D.load_live_stream_frames(engine, session)
    order = (lf.groupby("ssrc")["rx_wall"].min().sort_values().index.tolist())
    if len(order) != len(mkvs):
        print(f"  warning: {len(mkvs)} MKV files but {len(order)} RTP streams; pairing in order")
    ts, sigs = [], []
    for mkv, ssrc in zip(mkvs, order):
        mt = D.mkv_frame_times(mkv)
        w_live = int(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                     "stream=width", "-of", "csv=p=0", str(mkv)],
                                    check=True, capture_output=True, text=True).stdout.split()[0])
        k = w_live / w4k
        crop = tuple(int(round(v * k)) for v in crop_4k)
        sig = cached_led(mkv, crop, 1.0, hwaccel)
        n = min(len(sig), len(mt))
        rows = lf[lf["ssrc"] == ssrc]
        pts = rows["pts_ms"].to_numpy(float)
        idx = D.map_mkv_to_live(mt[:n], pts)
        t = np.full(n, np.nan)
        ok = idx >= 0
        t[ok] = D.phone_to_pc(fit, rows["t_rx_ns"].to_numpy(np.int64)[idx[ok]])
        print(f"  {mkv.name}: {n} frames, {ok.sum()} matched to live_frame rows")
        ts.append(t)
        sigs.append(sig[:n])
    return np.concatenate(ts), np.concatenate(sigs)


def process(engine, session, rec: dict, i: int, args, fits: dict) -> tuple[pd.DataFrame, dict] | None:
    fit = fits.setdefault(rec["phone_session"], D.fit_phone_clock(D.load_beacons(engine, rec["phone_session"])))
    paths = D.match_mp4s(rec, args.dir)
    print(f"\n=== recording {i}: phone session {rec['phone_session']} ===")
    if rec["requested_ns"] is not None:
        print(f"  record_start_requested -> record_started: {(rec['started_ns'] - rec['requested_ns']) / 1e6:.1f} ms")
    if rec["stopped_ns"] is not None:
        print(f"  recorded {(rec['stopped_ns'] - rec['started_ns']) / 1e9:.1f} s; stopped by the user: {rec['stop_requested']}")
    for m, p in zip(rec["media"], paths):
        print(f"  media_file {m['hhmmss']}  {m['size']:>11d} B  {p.name if p else 'NOT FOUND'}")
    if not rec["media"]:
        print("  no media_file event: skipped")
        return None
    if any(p is None for p in paths):
        print("  skipped: every file of the recording is needed (file time runs across them)")
        return None

    probes = [D.probe_mp4(p) for p in paths]
    fmap = D.fit_file_clock(rec, fit, [pr["duration"] for pr in probes])
    print(f"  file clock: {fmap['ppm']:+.0f} ppm against the PC clock ({fmap['source']}); "
          f"real rate {probes[0]['fps'] / fmap['scale']:.3f} fps for a {probes[0]['fps']:.3f} fps container")
    print("  media_file delay after the map's end of each file: "
          + " ".join(f"{d:.0f}" for d in fmap["delay_ms"]) + " ms"
          + (f" (a line through them would give {fmap['media_fit_ppm']:+.0f} ppm)"
             if fmap["media_fit_ppm"] is not None else ""))
    if not fmap["delay_ok"]:
        lo, hi = D.MEDIA_DELAY_OK_MS
        print(f"  WARNING: a delay outside {lo:.0f}..{hi:.0f} ms: a file missing or wrong, "
              "or the file clock differs from E3 (check with --led-crop)")

    frames, f0 = [], 0.0
    for k, (p, pr) in enumerate(zip(paths, probes)):
        print(f"  file {k}: {pr['codec']} {pr['profile']} {pr['w']}x{pr['h']} {pr['n']} frames "
              f"{pr['duration']:.3f} s (file time)")
        frames.append(pd.DataFrame({"recording": i, "file": p.name, "file_index": k,
                                    "frame": np.arange(pr["n"]), "t_file": pr["t"], "F": f0 + pr["t"]}))
        f0 += pr["duration"]
    fr = pd.concat(frames, ignore_index=True)
    fr["t_pc"] = fmap["t_start"] + fmap["scale"] * fr["F"]
    fr["t_pc_led"] = np.nan
    fmap["led"] = None

    if args.led_crop:
        crop = tuple(int(v) for v in args.led_crop.split(","))
        sig4k = np.concatenate([cached_led(p, crop, 0.5, args.hwaccel)[: pr["n"]]
                                for p, pr in zip(paths, probes)])
        if len(sig4k) != len(fr):
            raise SystemExit(f"LED signal has {len(sig4k)} frames, files have {len(fr)}")
        t_live, sig_live = live_led(engine, session, crop, probes[0]["w"], fit, args.hwaccel)
        off = D.led_offsets(t_live, sig_live, fr["F"].to_numpy(), sig4k, fmap)
        good = off[off["corr"] >= D.LED_MIN_CORR] if len(off) else off
        fmap["led"] = {"windows": off, "good": good}
        print(f"  LED: {len(off)} windows with a changing light, {len(good)} with corr >= {D.LED_MIN_CORR}")
        if len(good):
            print(f"    map error (LED - map): median {good['d_ms'].median():+.0f} ms, "
                  f"range {good['d_ms'].min():+.0f} .. {good['d_ms'].max():+.0f} ms")
        span = good["F"].max() - good["F"].min() if len(good) else 0.0
        if len(good) >= LED_REFINE_MIN_WINDOWS and span >= LED_REFINE_MIN_SPAN_S:
            d1, d0 = np.polyfit(good["F"], good["d_ms"] / 1e3, 1)
            r = good["d_ms"] / 1e3 - (d0 + d1 * good["F"])
            fmap["led"].update(d0=d0, d1=d1, resid_sd_ms=float(r.std() * 1e3))
            fr["t_pc_led"] = fmap["t_start"] + d0 + (fmap["scale"] + d1) * fr["F"]
            print(f"    refined: start {d0 * 1e3:+.0f} ms, rate {d1 * 1e6:+.0f} ppm "
                  f"(file clock {(fmap['scale'] + d1 - 1) * 1e6:+.0f} ppm), residual sd {r.std() * 1e3:.1f} ms; "
                  f"map vs refined at the end: {(fr['t_pc'] - fr['t_pc_led']).abs().max() * 1e3:.0f} ms")
            print(f"    first frame - record_started (refined): {(D.V17_S + d0) * 1e3:.0f} ms (V17)")
        else:
            print(f"    not refined (needs >= {LED_REFINE_MIN_WINDOWS} windows over >= {LED_REFINE_MIN_SPAN_S:.0f} s)")
    return fr, fmap


def make_plot(results, title, out) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(13, 4.5))
    for i, (fr, fm) in results:
        axes[0].plot(fm["f_end"], fm["delay_ms"], "o-", label=f"recording {i}")
        if fm["led"] is not None and len(fm["led"]["windows"]):
            w = fm["led"]["windows"]
            g = w["corr"] >= D.LED_MIN_CORR
            axes[1].plot(w["F"][g], w["d_ms"][g], "o", ms=4, label=f"recording {i}")
            axes[1].plot(w["F"][~g], w["d_ms"][~g], "x", ms=4, color="grey")
            if "d0" in fm["led"]:
                x = np.array([0, fm["f_end"][-1]])
                axes[1].plot(x, (fm["led"]["d0"] + fm["led"]["d1"] * x) * 1e3, "-", lw=0.8)
    axes[0].set(xlabel="file time since record start (s)", ylabel="ms",
                title="media_file arrival − map's end of file")
    axes[1].set(xlabel="file time since record start (s)", ylabel="ms",
                title="LED: 4K capture time − map (x: corr < %.1f)" % D.LED_MIN_CORR)
    for ax in axes:
        ax.axhline(0, color="k", lw=0.5)
        ax.legend(fontsize=7)
    fig.suptitle(title)
    fig.tight_layout()
    fig.savefig(out, dpi=110)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--list", action="store_true", help="list drone sessions with recordings")
    ap.add_argument("--session", help="drone capture_session (substring, e.g. 17:27)")
    ap.add_argument("--dir", type=Path, help="folder with the recording's MP4 files")
    ap.add_argument("--led-crop", help="x,y,w,h in 4K pixels around a light that changes (LED check)")
    ap.add_argument("--hwaccel", help="ffmpeg -hwaccel for decoding (e.g. cuda)")
    args = ap.parse_args()

    engine = C.make_engine()
    if args.list or not args.session:
        print(D.list_recording_sessions(engine).to_string(index=False))
        return
    if not args.dir:
        raise SystemExit("--dir is required")
    session = D.resolve_drone_session(engine, args.session)
    recs = D.split_recordings(D.load_recordings(engine, session))
    print(f"drone session {session}: {len(recs)} recording(s)")
    fits: dict = {}
    results = []
    for i, rec in enumerate(recs):
        r = process(engine, session, rec, i, args, fits)
        if r is not None:
            results.append((i, r))
    if not results:
        raise SystemExit("no recording with all of its files")

    tag = session_tag(session)
    C.DERIVED.mkdir(parents=True, exist_ok=True)
    C.FIGDIR.mkdir(parents=True, exist_ok=True)
    out = C.DERIVED / f"drone_file_frames_{tag}.parquet"
    pd.concat([r[0] for _, r in results], ignore_index=True).to_parquet(out, index=False)
    fig = C.FIGDIR / f"drone_filetime_{tag}.png"
    make_plot([(i, r) for i, r in results], f"Drone 4K file time, session {session}", fig)
    print(f"\nwrote {out.relative_to(C.REPO)} and {fig.relative_to(C.REPO)}")


if __name__ == "__main__":
    main()
