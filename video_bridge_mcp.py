# video_bridge_mcp.py
import json, subprocess, time
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv
from google import genai
from mcp.server.fastmcp import FastMCP
from reel_builder import human_jump_label, parse_ts, render_clean_reel

load_dotenv(Path(__file__).parent / ".env")
mcp = FastMCP("video-narrative-bridge")
KB_ROOT = Path(__file__).parent / "video_kb"
MODEL_ID = "gemini-4-hydrogen"
TTL_SAFE_SEC = 47 * 3600

client = genai.Client()


def load_scenes(video_id: str) -> list[dict]:
    p = KB_ROOT / video_id / "timeline.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_threads(video_id: str) -> dict:
    return json.loads((KB_ROOT / video_id / "threads.json").read_text(encoding="utf-8"))


def ensure_active_uri(video_id: str) -> dict:
    mp = KB_ROOT / video_id / "manifest.json"
    m = json.loads(mp.read_text(encoding="utf-8"))
    if time.time() - m.get("uploaded_at", 0) > TTL_SAFE_SEC:
        f = client.files.upload(file=m["local_path"])
        while f.state.name == "PROCESSING":
            time.sleep(3)
            f = client.files.get(name=f.name)
        m.update({"file_name": f.name, "file_uri": f.uri, "uploaded_at": time.time()})
        mp.write_text(json.dumps(m, indent=2), encoding="utf-8")
    return m


@mcp.tool()
def list_story_threads(video_id: str) -> dict:
    """List all discovered parallel storylines, participants, cross-thread links, and 60s viability."""
    catalog = load_threads(video_id)
    threads = sorted(catalog.get("threads", []), key=lambda t: t.get("reel_60s_viability", 0), reverse=True)
    return {
        "video_id": video_id,
        "overall_premise": catalog.get("overall_premise", ""),
        "threads": [
            {
                "thread_id": t["thread_id"],
                "title": t["title"],
                "thread_type": t["thread_type"],
                "core_participants": t.get("core_participants", []),
                "supporting_participants": t.get("supporting_participants", []),
                "premise": t.get("premise", ""),
                "hook_angle": t.get("hook_angle", ""),
                "reel_60s_viability": t.get("reel_60s_viability", 0),
                "beat_count": len(t.get("beat_chain", [])),
                "cross_thread_links": t.get("cross_thread_links", []),
            }
            for t in threads
        ],
    }


@mcp.tool()
def get_narrative_state(video_id: str, timestamp: str) -> dict:
    """Spoiler-safe narrative state at or before `timestamp`, plus active storylines at that point."""
    t = parse_ts(timestamp)
    prior = [s for s in load_scenes(video_id) if s.get("start_sec", 0) <= t]
    if not prior:
        return {"error": f"No scenes at or before {timestamp}"}
    current = next((s for s in prior if s["start_sec"] <= t <= s["end_sec"]), prior[-1])
    return {
        "queried_timestamp": timestamp,
        "active_scene": current,
        "story_so_far": current.get("story_so_far_after_scene"),
        "relationships_as_of_timestamp": current.get("relationships_snapshot", []),
        "active_threads_as_of_timestamp": current.get("active_threads_snapshot", {}),
    }


@mcp.tool()
def search_video_events(video_id: str, query: str, before_timestamp: Optional[str] = None) -> list[dict]:
    """Keyword search across indexed scenes; optional `before_timestamp` enforces spoiler safety."""
    terms = [w.lower() for w in query.split() if len(w) > 2]
    cutoff = parse_ts(before_timestamp) if before_timestamp else None
    hits = []
    for s in load_scenes(video_id):
        if cutoff is not None and s.get("start_sec", 0) > cutoff:
            continue
        blob = json.dumps(s, ensure_ascii=False).lower()
        score = sum(blob.count(term) for term in terms)
        if score > 0:
            hits.append((score, {
                "scene_id": s.get("scene_id"),
                "range": f"{s['start_ts']}-{s['end_ts']}",
                "what_happens": s.get("what_happens"),
                "thread_beats": s.get("thread_beats", []),
            }))
    hits.sort(key=lambda x: x[0], reverse=True)
    return [h[1] for h in hits[:8]]


@mcp.tool()
def plan_thread_reel(video_id: str, thread_id: str, target_sec: int = 60) -> dict:
    """Select an ordered, arc-balanced ~60s candidate plan for one parallel storyline."""
    catalog = load_threads(video_id)
    thread = next((t for t in catalog.get("threads", []) if t["thread_id"] == thread_id), None)
    if not thread:
        return {"error": f"Unknown thread_id: {thread_id}"}

    beats = thread.get("beat_chain", [])
    if not beats:
        return {"error": f"No beats recorded for {thread_id}"}

    # Prioritize arc spine: keep earliest setup + highest payoff/resolution + top middle escalations
    must_keep = [0]
    if len(beats) > 1:
        must_keep.append(len(beats) - 1)
    middle_ranked = sorted(
        [(i, b) for i, b in enumerate(beats) if i not in must_keep],
        key=lambda x: (x[1].get("viral_score", 0), x[1].get("role_in_thread") in {"pivot", "payoff", "escalation"}),
        reverse=True,
    )

    budget = target_sec + 6  # allow small buffer before final dialogue-boundary trims
    selected_idx = []
    total = 0.0

    def beat_dur(b: dict) -> float:
        s = b.get("recommended_clip_start_ts") or b["start_ts"]
        e = b.get("recommended_clip_end_ts") or b["end_ts"]
        return max(4.0, min(28.0, parse_ts(e) - parse_ts(s)))

    for idx in must_keep:
        d = beat_dur(beats[idx])
        if total + d <= budget or not selected_idx:
            selected_idx.append(idx)
            total += d

    for idx, b in middle_ranked:
        d = beat_dur(b)
        if total + d <= budget:
            selected_idx.append(idx)
            total += d

    selected_idx = sorted(set(selected_idx))
    chosen = [beats[i] for i in selected_idx]
    return {
        "thread_id": thread_id,
        "title": thread["title"],
        "thread_type": thread["thread_type"],
        "hook_angle": thread.get("hook_angle", ""),
        "standalone_summary": thread.get("standalone_summary", ""),
        "cross_thread_links": thread.get("cross_thread_links", []),
        "estimated_total_sec": round(total, 1),
        "recommended_beats": chosen,
        "available_other_beats": [beats[i] for i in range(len(beats)) if i not in selected_idx],
    }


@mcp.tool()
def audit_reel_flow(video_id: str, clips: list[dict]) -> list[dict]:
    """Audit transitions between clips: skipped reveals, time jumps, jump labels, and layout flips."""
    scenes = load_scenes(video_id)
    report = []
    for i in range(len(clips) - 1):
        c1, c2 = clips[i], clips[i + 1]
        end_1, start_2 = parse_ts(c1["end_ts"]), parse_ts(c2["start_ts"])
        gap = start_2 - end_1
        skipped = [s for s in scenes if s.get("end_sec", 0) > end_1 and s.get("start_sec", 0) < start_2]
        report.append({
            "transition": f"{i + 1} -> {i + 2}",
            "time_jump_sec": round(gap, 1),
            "suggested_jump_label": human_jump_label(gap),
            "layout_flip": c1.get("layout", "blur_stack") != c2.get("layout", "blur_stack"),
            "skipped_scenes": [s.get("scene_id") for s in skipped],
            "skipped_reveals": [r for s in skipped for r in s.get("new_info_or_reveals", [])][:6],
            "next_scene_links": next(
                (s.get("cross_thread_links", []) for s in scenes if s.get("start_sec", 0) <= start_2 <= s.get("end_sec", 0)),
                [],
            ),
        })
    return report


@mcp.tool()
def inspect_video_slice(video_id: str, start_ts: str, end_ts: str, question: str, fps: float = 1.5) -> str:
    """Re-watch a short slice (<=180s) for exact cut points, framing, gaze, tone, and body language."""
    m = ensure_active_uri(video_id)
    s, e = parse_ts(start_ts), parse_ts(end_ts)
    if e - s > 180:
        return "Refused: keep slice <= 180s."
    res = client.interactions.create(
        model=MODEL_ID,
        input=[
            {
                "type": "video",
                "uri": m["file_uri"],
                "mime_type": m["mime_type"],
                "processing": {
                    "type": "static",
                    "start_offset": f"{int(s)}s",
                    "end_offset": f"{int(e)}s",
                    "fps": fps,
                    "content_layers": ["frames", "audio"],
                },
            },
            {"type": "text", "text": question},
        ],
    )
    return res.output_text


@mcp.tool()
def build_story_package(
    video_id: str,
    thread_id: str,
    output_name: str,
    story_title: str,
    narrative_summary: str,
    connection_notes: str,
    clips: list[dict],
) -> dict:
    """Render clean_reel.mp4 + reel_base.srt + package.json + summary.md + weaker_model_prompt.txt.
    Each clip dict accepts: start_ts, end_ts, layout, x_offset_ratio, beat_role,
    story_beat, connection_to_prev, hook_line, characters_present, cross_thread_note."""
    manifest = json.loads((KB_ROOT / video_id / "manifest.json").read_text(encoding="utf-8"))
    master = Path(manifest["master_path"])
    srt = Path(manifest["srt_path"]) if manifest.get("srt_path") else None

    pkg_dir = KB_ROOT / video_id / "packages" / output_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    clean_mp4 = pkg_dir / "clean_reel.mp4"
    out_srt = pkg_dir / "reel_base.srt" if srt else None

    render_info = render_clean_reel(master, clips, clean_mp4, srt_path=srt, out_srt_path=out_srt)

    package = {
        "video_id": video_id,
        "thread_id": thread_id,
        "story_title": story_title,
        "duration_sec": render_info["duration_sec"],
        "clean_reel_path": render_info["clean_reel_path"],
        "reel_base_srt_path": render_info["reel_base_srt_path"],
        "narrative_summary": narrative_summary,
        "connection_notes": connection_notes,
        "segments": render_info["segments"],
    }
    pkg_json_path = pkg_dir / "package.json"
    pkg_json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False), encoding="utf-8")

    # Human-readable summary with synchronized source + reel timestamps
    md_lines = [
        f"# {story_title}",
        f"**Video:** `{video_id}` | **Thread:** `{thread_id}` | **Duration:** {render_info['duration_sec']}s",
        "",
        "## Story Summary",
        narrative_summary,
        "",
        "## How Every Clip Connects",
        connection_notes,
        "",
        "## Clip-by-Clip Timeline",
    ]
    for seg in render_info["segments"]:
        md_lines.append(
            f"- **[{seg['reel_range']}]** *(source {seg['source_start_ts']}–{seg['source_end_ts']}, "
            f"{seg['beat_role'] or 'beat'})*: {seg['story_beat']}"
        )
        if seg["connection_to_prev"]:
            md_lines.append(f"  - *Link:* {seg['connection_to_prev']}")
        if seg["recommended_jump_label"]:
            md_lines.append(f"  - *Suggested jump card:* `{seg['recommended_jump_label']}`")
        if seg["cross_thread_note"]:
            md_lines.append(f"  - *Cross-thread tie-in:* {seg['cross_thread_note']}")
    summary_md_path = pkg_dir / "summary.md"
    summary_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    # Ready-to-paste prompt for Stage B weaker model
    weaker_prompt = f"""You are a short-form video editor. You are given a finished ~{round(render_info['duration_sec'])}s clip's metadata JSON below.
Generate crisp on-screen text overlays ONLY—do NOT invent plot facts not in the JSON.

RULES:
- `hook_card`: 1 short opening banner (<= 8 words), placed from 0.0 to 3.0s.
- `narrative_cards`: 2–5 short cards (<= 7 words each) for time jumps (e.g., "20 min later") or quick story context shifts. Avoid placing cards during the hook_card window (0.0–3.2s). Use style "jump_card" for time skips and "context_tag" for brief context framing.
- Use reel timestamps (`reel_start_sec` / `reel_end_sec`), NOT source timestamps.
- Return ONLY valid JSON matching:
{{
  "hook_card": {{"start_sec": 0.0, "end_sec": 3.0, "text": "..."}},
  "narrative_cards": [
    {{"start_sec": 14.5, "end_sec": 17.0, "text": "20 min later", "style": "jump_card"}}
  ]
}}

CLIP PACKAGE JSON:
{json.dumps(package, ensure_ascii=False)}
"""
    prompt_path = pkg_dir / "weaker_model_prompt.txt"
    prompt_path.write_text(weaker_prompt, encoding="utf-8")

    return {
        "package_dir": str(pkg_dir.resolve()),
        "clean_reel_path": str(clean_mp4.resolve()),
        "reel_base_srt_path": render_info["reel_base_srt_path"],
        "package_json_path": str(pkg_json_path.resolve()),
        "summary_md_path": str(summary_md_path.resolve()),
        "weaker_model_prompt_path": str(prompt_path.resolve()),
        "duration_sec": render_info["duration_sec"],
    }


@mcp.tool()
def extract_keyframe_strip(video_id: str, start_ts: str, end_ts: str, cols: int = 3, rows: int = 3) -> str:
    """Create a JPEG grid of frames across a window to check speaker position and framing."""
    m = ensure_active_uri(video_id)
    s, e = parse_ts(start_ts), parse_ts(end_ts)
    fps = (cols * rows) / max(1.0, e - s)
    out = KB_ROOT / video_id / f"strip_{int(s)}_{int(e)}.jpg"
    subprocess.check_call([
        "ffmpeg", "-y", "-ss", str(s), "-to", str(e),
        "-i", m["local_path"], "-vf", f"fps={fps:.4f},scale=640:-1,tile={cols}x{rows}",
        "-frames:v", "1", str(out),
    ])
    return str(out)


if __name__ == "__main__":
    mcp.run(transport="stdio")
