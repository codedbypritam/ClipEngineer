# finish_reel.py
import argparse, json, subprocess, tempfile, textwrap
from pathlib import Path
from typing import Optional
from reel_builder import fmt_srt_time, parse_srt, probe_duration


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    cs = int(round(sec * 100))
    h, r = divmod(cs, 360000)
    m, r = divmod(r, 6000)
    s, c = divmod(r, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _esc_ass(text: str, width: int) -> str:
    safe = text.replace("\\", "").replace("{", "(").replace("}", ")").strip()
    return r"\N".join(textwrap.wrap(safe, width=width))


def transcribe_with_faster_whisper(video_path: Path, out_srt: Path, model_size: str = "small") -> Path:
    """Optional fallback when the source video had no embedded subtitle track."""
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "No SRT found. Either pass --srt path/to/subs.srt or install `pip install faster-whisper`."
        ) from exc
    wm = WhisperModel(model_size, compute_type="int8")
    segments, _ = wm.transcribe(str(video_path), vad_filter=True)
    blocks = []
    for i, seg in enumerate(segments, 1):
        txt = seg.text.strip()
        if txt:
            blocks.append(f"{i}\n{fmt_srt_time(seg.start)} --> {fmt_srt_time(seg.end)}\n{txt}\n")
    out_srt.write_text("\n".join(blocks), encoding="utf-8")
    return out_srt


def build_final_ass(
    srt_path: Optional[Path],
    overlays: dict,
    duration_sec: float,
    out_ass: Path,
) -> None:
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Subtitle,Arial,54,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,2,100,100,360,1
Style: HookBanner,Arial,56,&H00000000,&H00000000,&H0000D5FF,&H00000000,-1,0,0,0,100,100,0,0,3,14,0,8,100,100,260,1
Style: JumpCard,Arial,46,&H003DD9FF,&H003DD9FF,&H33141414,&H00000000,-1,0,0,0,100,100,1,0,3,12,0,8,120,120,420,1
Style: ContextTag,Arial,44,&H00FFFFFF,&H00FFFFFF,&H44111111,&H00000000,-1,0,0,0,100,100,0,0,3,12,0,8,120,120,260,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []

    # 1) Opening hook banner
    hook = overlays.get("hook_card")
    hook_end = 0.0
    if hook and hook.get("text"):
        s = max(0.0, min(duration_sec - 0.5, float(hook.get("start_sec", 0.0))))
        e = max(s + 0.8, min(duration_sec, float(hook.get("end_sec", 3.0))))
        hook_end = e
        events.append(
            f"Dialogue: 2,{_fmt_ass_time(s)},{_fmt_ass_time(e)},HookBanner,,0,0,0,,"
            r"{\fad(150,250)}" + _esc_ass(hook["text"], width=26)
        )

    # 2) Narrative / time-jump cards (clamped so top cards never collide with hook_card)
    prev_card_end = hook_end
    for card in sorted(overlays.get("narrative_cards", []), key=lambda c: float(c.get("start_sec", 0.0))):
        if not card.get("text"):
            continue
        style = "JumpCard" if card.get("style") == "jump_card" else "ContextTag"
        s = max(0.0, float(card.get("start_sec", 0.0)))
        e = min(duration_sec, float(card.get("end_sec", s + 2.5)))
        if style == "ContextTag" and s < prev_card_end + 0.1:
            s = prev_card_end + 0.1
        if e - s < 0.8:
            continue
        width = 24 if style == "JumpCard" else 28
        events.append(
            f"Dialogue: 1,{_fmt_ass_time(s)},{_fmt_ass_time(e)},{style},,0,0,0,,"
            r"{\fad(180,220)}" + _esc_ass(card["text"], width=width)
        )
        if style == "ContextTag":
            prev_card_end = max(prev_card_end, e)

    # 3) Bottom safe-zone subtitles
    if srt_path and srt_path.exists():
        for q_s, q_e, txt in parse_srt(srt_path):
            s = max(0.0, q_s)
            e = min(duration_sec, q_e)
            if e - s < 0.15:
                continue
            events.append(
                f"Dialogue: 0,{_fmt_ass_time(s)},{_fmt_ass_time(e)},Subtitle,,0,0,0,,"
                + _esc_ass(txt, width=32)
            )

    out_ass.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


def main():
    p = argparse.ArgumentParser(description="Stage B: burn subtitles & narrative cards onto clean_reel.mp4")
    p.add_argument("package_dir", type=Path, help="Folder created by build_story_package")
    p.add_argument("--overlays", type=Path, required=True, help="JSON returned by the weaker model")
    p.add_argument("--srt", type=Path, default=None, help="Override SRT file (optional)")
    p.add_argument("--transcribe", action="store_true", help="Run faster-whisper if no SRT exists")
    p.add_argument("--output", type=Path, default=None)
    args = p.parse_args()

    pkg = json.loads((args.package_dir / "package.json").read_text(encoding="utf-8"))
    clean_mp4 = Path(pkg["clean_reel_path"])
    duration = probe_duration(clean_mp4)
    overlays = json.loads(args.overlays.read_text(encoding="utf-8"))

    srt_path: Optional[Path] = args.srt
    if srt_path is None and pkg.get("reel_base_srt_path"):
        cand = Path(pkg["reel_base_srt_path"])
        if cand.exists():
            srt_path = cand
    if srt_path is None and args.transcribe:
        srt_path = transcribe_with_faster_whisper(clean_mp4, args.package_dir / "whisper_subs.srt")

    out_mp4 = args.output or (args.package_dir / "final_reel.mp4")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        ass_file = tmp_dir / "final.ass"
        build_final_ass(srt_path, overlays, duration, ass_file)
        subprocess.check_call([
            "ffmpeg", "-y", "-i", str(clean_mp4.resolve()),
            "-vf", "ass=final.ass",
            "-c:v", "libx264", "-crf", "20", "-preset", "fast",
            "-c:a", "copy", str(out_mp4.resolve()),
        ], cwd=tmp_dir)

    print(f"Final reel written to {out_mp4.resolve()} ({duration:.2f}s)")


if __name__ == "__main__":
    main()
