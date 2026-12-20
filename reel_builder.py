# reel_builder.py
import re, subprocess, tempfile
from pathlib import Path
from typing import Optional

XFADE_DUR = 0.35


def parse_ts(ts: str) -> float:
    parts = [float(p) for p in ts.strip().replace(",", ".").split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise ValueError(f"Invalid timestamp: {ts}")


def fmt_ts(sec: float) -> str:
    sec = max(0.0, sec)
    m, s = divmod(int(round(sec)), 60)
    return f"{m:02d}:{s:02d}"


def fmt_srt_time(sec: float) -> str:
    sec = max(0.0, sec)
    ms = int(round(sec * 1000))
    h, r = divmod(ms, 3600000)
    m, r = divmod(r, 60000)
    s, milli = divmod(r, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def human_jump_label(gap_sec: float) -> str:
    if gap_sec < -60:
        return "Earlier..."
    if gap_sec < 120:
        return ""
    if gap_sec < 3600:
        return f"{round(gap_sec / 60)} min later"
    return f"{gap_sec / 3600:.1f} hr later"


def probe_duration(path: Path) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ], text=True).strip()
    return float(out)


def parse_srt(srt_path: Path) -> list[tuple[float, float, str]]:
    text = srt_path.read_text(encoding="utf-8", errors="ignore").replace("\r\n", "\n")
    cues = []
    for block in re.split(r"\n{2,}", text.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        t_line = lines[1] if "-->" in lines[1] else lines[0]
        if "-->" not in t_line:
            continue
        a, b = [p.strip() for p in t_line.split("-->")[:2]]
        b = b.split()[0]
        body = " ".join(lines[2:] if t_line == lines[1] else lines[1:])
        body = re.sub(r"<[^>]+>", "", body).replace("{", "").replace("}", "").strip()
        if body:
            cues.append((parse_ts(a), parse_ts(b), body))
    return cues


def write_retimed_srt(
    srt_path: Path,
    clip_windows: list[tuple[float, float]],
    reel_starts: list[float],
    out_srt: Path,
) -> None:
    cues = parse_srt(srt_path)
    out_blocks = []
    prev_end = 0.0
    idx = 1
    for (cs, ce), r_start in zip(clip_windows, reel_starts):
        for q_s, q_e, txt in cues:
            if q_e <= cs or q_s >= ce:
                continue
            local_s = max(prev_end, max(cs, q_s) - cs + r_start)
            local_e = min(ce, q_e) - cs + r_start
            if local_e - local_s < 0.15:
                continue
            out_blocks.append(f"{idx}\n{fmt_srt_time(local_s)} --> {fmt_srt_time(local_e)}\n{txt}\n")
            prev_end = local_e
            idx += 1
    out_srt.write_text("\n".join(out_blocks), encoding="utf-8")


def _video_filter(layout: str = "letterbox_black", x_ratio: float = 0.5) -> str:
    # Default: 1080x1920 (9:16), full clip preserved, solid black bars top & bottom
    return (
        "scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
        "setsar=1,fps=30,settb=AVTB,format=yuv420p"
    )


def render_clean_reel(
    master_path: Path,
    clips: list[dict],
    out_path: Path,
    srt_path: Optional[Path] = None,
    out_srt_path: Optional[Path] = None,
    xfade_dur: float = XFADE_DUR,
    pad_before: float = 0.2,
    pad_after: float = 0.3,
) -> dict:
    """Render a clean 1080x1920 MP4 (no burned-in overlays) + measured segment map + retimed SRT."""
    if not clips:
        raise ValueError("No clips supplied.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    master_dur = probe_duration(master_path)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        seg_paths, seg_durs, clip_windows = [], [], []

        for idx, c in enumerate(clips):
            s = max(0.0, parse_ts(c["start_ts"]) - pad_before)
            e = min(master_dur, parse_ts(c["end_ts"]) + pad_after)
            dur = e - s
            if dur < max(1.0, xfade_dur * 2):
                raise ValueError(f"Clip {idx} ({c['start_ts']}-{c['end_ts']}) is too short ({dur:.2f}s).")
            seg = tmp_dir / f"seg_{idx:02d}.mp4"
            vf = _video_filter(c.get("layout", "letterbox_black"), float(c.get("x_offset_ratio", 0.5)))
            af = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
            subprocess.check_call([
                "ffmpeg", "-y", "-ss", f"{s:.3f}", "-i", str(master_path), "-t", f"{dur:.3f}",
                "-filter_complex", f"[0:v]{vf}[v];[0:a]{af}[a]",
                "-map", "[v]", "-map", "[a]",
                "-c:v", "libx264", "-crf", "20", "-preset", "fast",
                "-c:a", "aac", "-b:a", "192k", str(seg),
            ])
            seg_paths.append(seg)
            seg_durs.append(probe_duration(seg))
            clip_windows.append((s, e))

        reel_starts = [0.0]
        running_len = seg_durs[0]
        for i in range(1, len(seg_durs)):
            offset = running_len - xfade_dur
            reel_starts.append(offset)
            running_len = offset + seg_durs[i]

        if len(seg_paths) == 1:
            joined = seg_paths[0]
        else:
            joined = tmp_dir / "joined.mp4"
            inputs = []
            for p in seg_paths:
                inputs.extend(["-i", str(p)])
            fc_parts = []
            v_prev, a_prev = "[0:v]", "[0:a]"
            for i in range(1, len(seg_paths)):
                v_out, a_out = f"[v{i}]", f"[a{i}]"
                off = reel_starts[i]
                fc_parts.append(f"{v_prev}[{i}:v]xfade=transition=fade:duration={xfade_dur:.3f}:offset={off:.3f}{v_out}")
                fc_parts.append(f"{a_prev}[{i}:a]acrossfade=d={xfade_dur:.3f}:c1=tri:c2=tri{a_out}")
                v_prev, a_prev = v_out, a_out
            subprocess.check_call([
                "ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc_parts),
                "-map", v_prev, "-map", a_prev,
                "-c:v", "libx264", "-crf", "19", "-preset", "fast",
                "-c:a", "aac", "-b:a", "192k", str(joined),
            ])

        subprocess.check_call(["ffmpeg", "-y", "-i", str(joined), "-c", "copy", str(out_path.resolve())])

        wrote_srt = False
        if srt_path and srt_path.exists() and out_srt_path:
            write_retimed_srt(srt_path, clip_windows, reel_starts, out_srt_path)
            wrote_srt = True

    measured_segments = []
    for i, c in enumerate(clips):
        src_s, src_e = clip_windows[i]
        r_s = round(reel_starts[i], 2)
        r_e = round(reel_starts[i] + seg_durs[i], 2)
        jump_sec = 0.0 if i == 0 else round(src_s - clip_windows[i - 1][1], 1)
        measured_segments.append({
            "index": i + 1,
            "source_start_ts": fmt_ts(src_s),
            "source_end_ts": fmt_ts(src_e),
            "reel_start_sec": r_s,
            "reel_end_sec": r_e,
            "reel_range": f"{fmt_ts(r_s)}-{fmt_ts(r_e)}",
            "time_jump_from_prev_sec": jump_sec,
            "recommended_jump_label": "" if i == 0 else human_jump_label(jump_sec),
            "layout": c.get("layout", "blur_stack"),
            "beat_role": c.get("beat_role", ""),
            "story_beat": c.get("story_beat", ""),
            "connection_to_prev": c.get("connection_to_prev", ""),
            "hook_line": c.get("hook_line", ""),
            "characters_present": c.get("characters_present", []),
            "cross_thread_note": c.get("cross_thread_note", ""),
        })

    return {
        "clean_reel_path": str(out_path.resolve()),
        "reel_base_srt_path": str(out_srt_path.resolve()) if wrote_srt else None,
        "duration_sec": round(probe_duration(out_path), 2),
        "segments": measured_segments,
    }
