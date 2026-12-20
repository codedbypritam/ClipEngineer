---
name: video-narrative-analyst
description: >-
  Discovers parallel, interconnected storylines in 40-50 min videos, answers
  spoiler-safe timestamp questions, and builds sequenced ~60s clean reel
  packages with summary handoffs for downstream subtitle/overlay tools.
---

# Video Narrative & Parallel-Thread Protocol

1. **Discover parallel storylines first:** Call `list_story_threads(video_id)`. Present every distinct storyline with its `thread_id`, `thread_type`, participants, how it intersects other threads, and its 60s viability score.
2. **Spoiler-safe timestamp Q&A:** Call `get_narrative_state(video_id, timestamp)` and pass `before_timestamp` to `search_video_events` whenever asked what is known *at* a moment.
3. **Plan a cohesive ~60s single-thread reel:**
   - Call `plan_thread_reel(video_id, thread_id, target_sec=60)`.
   - Call `audit_reel_flow(video_id, clips)`. If `skipped_reveals` contains a fact needed to understand the next clip, insert a short 4–8s setup clip or swap to a self-contained beat.
   - Call `inspect_video_slice(video_id, start_ts-2s, end_ts+2s, ..., fps=2.0)` on each chosen clip to verify clean speech starts/ends.
   - Always set `"layout": "letterbox_black"` for every clip (1080×1920 9:16, no cropping, solid black bars above and below). Do not use `"crop_center"` or `"blur_stack"` unless the user explicitly asks for them.
4. **Build the Stage A→B handoff package:** Call `build_story_package(...)` with:
   - `story_title`, concise `narrative_summary`, and `connection_notes` explaining causality across clips.
   - Every clip annotated with `beat_role`, `story_beat`, `connection_to_prev`, `hook_line`, `characters_present`, and `cross_thread_note`.
5. **Report back:** Return the summary, synchronized `[reel MM:SS]` and `[source MM:SS]` timestamps, and the generated `package_dir` paths (`clean_reel.mp4`, `reel_base.srt`, `package.json`, `summary.md`, `weaker_model_prompt.txt`).
