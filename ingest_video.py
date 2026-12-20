# ingest_video.py
import argparse, json, math, re, subprocess, time
from pathlib import Path
from typing import Optional
from google import genai

WINDOW_SEC = 300
OVERLAP_SEC = 30
STRIDE_SEC = WINDOW_SEC - OVERLAP_SEC

client = genai.Client()


def get_duration(video_path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", video_path,
    ], text=True).strip()
    return float(out)


def fmt_ts(sec: float) -> str:
    sec = max(0, int(sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def extract_json(text: str) -> dict:
    raw = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start:end + 1])
        raise


def build_proxy(master_path: Path, proxy_path: Path) -> None:
    proxy_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.check_call([
        "ffmpeg", "-y", "-i", str(master_path),
        "-vf", "scale=-2:720,fps=10",
        "-c:v", "libx264", "-crf", "28", "-preset", "fast",
        "-c:a", "aac", "-b:a", "64k", "-ac", "1",
        str(proxy_path),
    ])


def try_extract_srt(master_path: Path, srt_out: Path) -> Optional[Path]:
    probe = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "s:0",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1", str(master_path),
    ], capture_output=True, text=True)
    codec = probe.stdout.strip().lower()
    if not codec or codec in {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}:
        return None
    res = subprocess.run(
        ["ffmpeg", "-y", "-i", str(master_path), "-map", "0:s:0", str(srt_out)],
        capture_output=True, text=True,
    )
    return srt_out if res.returncode == 0 and srt_out.exists() else None


def upload_and_wait(video_path: Path):
    f = client.files.upload(file=str(video_path))
    while f.state.name == "PROCESSING":
        time.sleep(3)
        f = client.files.get(name=f.name)
    if f.state.name != "ACTIVE":
        raise RuntimeError(f"Upload failed: {f.state.name}")
    return f


def build_chunk_prompt(
    start_s: int,
    end_s: int,
    new_from_s: int,
    state: dict,
    thread_hints: list[str],
) -> str:
    hints_block = ""
    if thread_hints:
        hints_block = (
            "OPTIONAL STORYLINE PATTERNS TO WATCH FOR (still discover anything else genuinely present):\n- "
            + "\n- ".join(thread_hints)
            + "\n"
        )
    return f"""Analyze this video segment from {fmt_ts(start_s)} to {fmt_ts(end_s)}.
The lead-in ({fmt_ts(start_s)} to {fmt_ts(new_from_s)}) overlaps the previous chunk ONLY for continuity.
Start logging new scenes at or after {fmt_ts(new_from_s)}.

CURRENT RUNNING STATE BEFORE THIS SEGMENT (JSON):
{json.dumps(state, ensure_ascii=False)}

{hints_block}
RULES:
1. Reuse existing character IDs and `active_threads` IDs whenever the people or storyline continue. Use stable visual IDs for unnamed people (e.g., "char_guest_red_jacket"). Never reveal later facts.
2. A single scene can advance MULTIPLE parallel storylines—record every storyline it touches inside `thread_beats`.
3. Capture spoken plot, silent reactions, glances, prop handoffs, interruptions, power shifts, and emotional turns.
4. For every `thread_beat`, suggest a tight, self-contained 8–28 second clip window (`suggested_start_ts` / `suggested_end_ts`) that starts and ends on clean sentence/action boundaries.
5. Record `cross_thread_links` whenever one storyline triggers, interrupts, mirrors, or depends on another.
6. All timestamps must be MM:SS (or HH:MM:SS) on the FULL video timeline starting at 00:00.

Return ONLY valid JSON:
{{
  "scenes": [
    {{
      "scene_id": "sc_001",
      "start_ts": "MM:SS",
      "end_ts": "MM:SS",
      "start_sec": 0,
      "end_sec": 0,
      "location": "string",
      "characters_present": ["char_id"],
      "what_happens": "concise factual summary",
      "dialogue_summary": "key lines, disclosures, banter, or shifts (short verbatim quotes where pivotal)",
      "interactions": [
        {{
          "participants": ["char_a", "char_b"],
          "dynamic": "e.g., testing trust, guarded, confronting, supportive, bantering",
          "visual_and_vocal_cues": "expression, posture, blocking, tone",
          "power_shift": "who gains/loses leverage"
        }}
      ],
      "thread_beats": [
        {{
          "thread_id": "thread_slug",
          "role_in_thread": "setup|complication|escalation|pivot|payoff|resolution",
          "beat_summary": "what changes in this storyline during this scene",
          "depends_on_scene_ids": ["sc_000"],
          "is_standalone_clip": true,
          "suggested_start_ts": "MM:SS",
          "suggested_end_ts": "MM:SS",
          "hook_line": "strongest short line or visual moment for a 60s reel",
          "shot_type": "wide_group|two_shot|closeup",
          "viral_score": 8
        }}
      ],
      "cross_thread_links": [
        {{
          "from_thread": "thread_a",
          "to_thread": "thread_b",
          "link_reason": "how one thread affects or informs the other here"
        }}
      ],
      "story_so_far_after_scene": "cumulative story up to end_ts",
      "new_info_or_reveals": ["new facts established in this scene"],
      "open_threads_delta": {{"opened": ["..."], "resolved": ["..."]}}
    }}
  ],
  "updated_state": {{
    "story_so_far": "cumulative summary up to {fmt_ts(end_s)}",
    "characters": {{
      "char_id": {{
        "display_name": "name or stable descriptor",
        "visual_anchors": "clothing, distinguishing features",
        "current_goal": "as of {fmt_ts(end_s)}",
        "knowledge_state": "what they know or mistakenly believe",
        "arc_notes": "running development"
      }}
    }},
    "relationships": [
      {{"pair": ["char_a", "char_b"], "status": "dynamic", "tension_level": "low|medium|high", "last_changed_ts": "MM:SS"}}
    ],
    "active_threads": {{
      "thread_slug": {{
        "working_title": "short descriptive title",
        "thread_type": "central_problem_arc|subject_journey|relationship_arc|conflict_arc|ensemble_subplot|thematic_thread",
        "core_participants": ["char_a", "char_b"],
        "status_so_far": "where this storyline stands at {fmt_ts(end_s)}"
      }}
    }},
    "open_threads": ["unresolved mysteries, goals, or tensions"]
  }}
}}"""


def consolidate_threads(
    model_id: str,
    video_id: str,
    scenes: list[dict],
    latest_state: dict,
) -> dict:
    """Pass 2: merge fragmented thread IDs into a clean, generic catalog of parallel storylines."""
    compact_scenes = [
        {
            "scene_id": s.get("scene_id"),
            "range": f"{s.get('start_ts')}-{s.get('end_ts')}",
            "characters": s.get("characters_present", []),
            "what_happens": s.get("what_happens"),
            "new_info": s.get("new_info_or_reveals", []),
            "thread_beats": s.get("thread_beats", []),
            "cross_thread_links": s.get("cross_thread_links", []),
        }
        for s in scenes
    ]
    prompt = f"""You are consolidating parallel storylines across an entire video ("{video_id}").
Review the chronological scene digest and character directory below.

CHARACTERS:
{json.dumps(latest_state.get("characters", {}), ensure_ascii=False)}

ACTIVE THREADS DRAFT:
{json.dumps(latest_state.get("active_threads", {}), ensure_ascii=False)}

SCENES:
{json.dumps(compact_scenes, ensure_ascii=False)}

TASKS:
1. Merge any duplicate or fragmented thread IDs that track the same storyline. List every remapped old_id -> canonical_id in `thread_alias_map`.
2. Return distinct, compelling parallel storylines (typically 3–7 for a 40–50 min video), including central problem arcs, personal subject journeys, two-person dynamics/conflicts, and side-character subplots when present.
3. For each canonical thread, assemble an ordered `beat_chain` tracing setup -> complication/escalation -> pivot -> payoff/resolution, marking how each beat connects to the previous one.
4. Explain `cross_thread_links` (moments where two parallel storylines intersect or change each other).
5. Score `reel_60s_viability` (1–10) for standalone 60-second short-form storytelling and pitch a concise `hook_angle`.

Return ONLY valid JSON:
{{
  "video_id": "{video_id}",
  "overall_premise": "1-2 sentences summarizing the full video",
  "thread_alias_map": {{"old_thread_id": "canonical_thread_id"}},
  "threads": [
    {{
      "thread_id": "canonical_thread_id",
      "title": "Human-readable title",
      "thread_type": "central_problem_arc|subject_journey|relationship_arc|conflict_arc|ensemble_subplot|thematic_thread",
      "core_participants": ["char_id"],
      "supporting_participants": ["char_id"],
      "premise": "what this storyline is about",
      "standalone_summary": "concise full-arc summary from start to end",
      "hook_angle": "compelling opening premise for a 60s clip",
      "reel_60s_viability": 9,
      "cross_thread_links": [
        {{"other_thread_id": "canonical_id", "intersection_ts": "MM:SS", "how_they_connect": "string"}}
      ],
      "beat_chain": [
        {{
          "scene_id": "sc_001",
          "start_ts": "MM:SS",
          "end_ts": "MM:SS",
          "role_in_thread": "setup|complication|escalation|pivot|payoff|resolution",
          "beat_summary": "string",
          "connects_from_previous": "why this moment follows naturally from the prior beat",
          "depends_on_scene_ids": [],
          "recommended_clip_start_ts": "MM:SS",
          "recommended_clip_end_ts": "MM:SS",
          "hook_line": "string",
          "shot_type": "wide_group|two_shot|closeup",
          "viral_score": 8
        }}
      ]
    }}
  ]
}}"""
    res = client.interactions.create(model=model_id, input=[{"type": "text", "text": prompt}])
    return extract_json(res.output_text)


def apply_thread_aliases(scenes: list[dict], alias_map: dict[str, str]) -> list[dict]:
    if not alias_map:
        return scenes
    for s in scenes:
        for b in s.get("thread_beats", []):
            tid = b.get("thread_id")
            if tid in alias_map:
                b["thread_id"] = alias_map[tid]
        for lk in s.get("cross_thread_links", []):
            if lk.get("from_thread") in alias_map:
                lk["from_thread"] = alias_map[lk["from_thread"]]
            if lk.get("to_thread") in alias_map:
                lk["to_thread"] = alias_map[lk["to_thread"]]
    return scenes


def ingest(
    master_path: Path,
    video_id: str,
    proxy_path: Optional[Path] = None,
    srt_path: Optional[Path] = None,
    profile_path: Optional[Path] = None,
    fps: float = 1.0,
    model_id: str = "gemini-4-hydrogen",
) -> None:
    out_dir = Path("video_kb") / video_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) Proxy & subtitles
    if proxy_path is None:
        proxy_path = out_dir / "proxy.mp4"
        print(f"Building analysis proxy -> {proxy_path}")
        build_proxy(master_path, proxy_path)

    if srt_path is None:
        srt_path = try_extract_srt(master_path, out_dir / "episode.srt")
        print(f"Embedded subtitles: {srt_path if srt_path else 'none detected (optional)'}")

    profile = json.loads(profile_path.read_text(encoding="utf-8")) if profile_path else {}
    seed_chars = profile.get("optional_cast_seeds", {})
    thread_hints = profile.get("optional_thread_hints", [])

    duration = get_duration(str(proxy_path))
    print(f"Duration: {fmt_ts(duration)} ({duration:.1f}s)")

    uploaded = upload_and_wait(proxy_path)
    manifest = {
        "video_id": video_id,
        "master_path": str(master_path.resolve()),
        "local_path": str(proxy_path.resolve()),
        "srt_path": str(srt_path.resolve()) if srt_path else None,
        "profile_path": str(profile_path.resolve()) if profile_path else None,
        "duration_sec": duration,
        "file_name": uploaded.name,
        "file_uri": uploaded.uri,
        "mime_type": uploaded.mime_type or "video/mp4",
        "uploaded_at": time.time(),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # 2) Pass 1: rolling-window extraction
    state = {
        "story_so_far": "Video has just begun.",
        "characters": seed_chars,
        "relationships": [],
        "active_threads": {},
        "open_threads": [],
    }
    all_scenes: list[dict] = []
    num_chunks = math.ceil(duration / STRIDE_SEC)

    for i in range(num_chunks):
        new_from = i * STRIDE_SEC
        if new_from >= duration:
            break
        start_s = max(0, new_from - (OVERLAP_SEC if i > 0 else 0))
        end_s = min(int(math.ceil(duration)), new_from + STRIDE_SEC)
        prompt = build_chunk_prompt(start_s, end_s, new_from, state, thread_hints)
        print(f"[Pass 1: {i+1}/{num_chunks}] {fmt_ts(start_s)}–{fmt_ts(end_s)}")

        for attempt in range(3):
            try:
                res = client.interactions.create(
                    model=model_id,
                    input=[
                        {
                            "type": "video",
                            "uri": uploaded.uri,
                            "mime_type": manifest["mime_type"],
                            "processing": {
                                "type": "static",
                                "start_offset": f"{start_s}s",
                                "end_offset": f"{end_s}s",
                                "fps": fps,
                                "content_layers": ["frames", "audio"],
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                )
                payload = extract_json(res.output_text)
                break
            except Exception as exc:
                if attempt == 2:
                    raise
                print(f"  Retry {attempt+1} after error: {exc}")
                time.sleep(2 ** (attempt + 1))

        updated = payload["updated_state"]
        for scene in payload.get("scenes", []):
            scene["chunk_index"] = i
            scene["relationships_snapshot"] = updated.get("relationships", [])
            scene["active_threads_snapshot"] = updated.get("active_threads", {})
            all_scenes.append(scene)
        state = updated

    # 3) Pass 2: consolidate parallel storylines & align aliases
    print("[Pass 2] Consolidating parallel storylines into threads.json...")
    threads_catalog = consolidate_threads(model_id, video_id, all_scenes, state)
    all_scenes = apply_thread_aliases(all_scenes, threads_catalog.get("thread_alias_map", {}))

    timeline_path = out_dir / "timeline.jsonl"
    timeline_path.write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in all_scenes) + "\n",
        encoding="utf-8",
    )
    (out_dir / "state_latest.json").write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "threads.json").write_text(json.dumps(threads_catalog, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Done. Indexed {len(all_scenes)} scenes and {len(threads_catalog.get('threads', []))} parallel threads in {out_dir}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Generic two-pass video narrative & parallel-thread indexer")
    p.add_argument("master_path", type=Path)
    p.add_argument("video_id")
    p.add_argument("--proxy", type=Path, default=None)
    p.add_argument("--srt", type=Path, default=None)
    p.add_argument("--profile", type=Path, default=None)
    p.add_argument("--fps", type=float, default=1.0)
    p.add_argument("--model", default="gemini-4-hydrogen")
    args = p.parse_args()
    ingest(args.master_path, args.video_id, args.proxy, args.srt, args.profile, args.fps, args.model)
