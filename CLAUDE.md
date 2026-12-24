# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# install (editable, with dev tools)
uv venv && uv pip install -e ".[audio,stt,batch,dev]"

# lint + test (the CI gate)
ruff check src tests && pytest

# single test file / single test
pytest tests/test_identify.py
pytest tests/test_identify.py::test_match_catalog_finds_alias -v

# run the CLI without installing the console script
python -m soopts <subcommand> ...
```

There is no separate build step — this is a pure-Python package (`setuptools`, src layout).

## Architecture

### Three entry points into the same lower-level modules

- **Manual CLI pipeline** (`cli.py`): a human runs `collect` → `songs`/`clips` one VOD at a time,
  reviewing/editing `clips.json` between steps. `clips.json` holds song spans + lyrics, not files.
- **Batch pipeline** (`batch.py`, driven by `soopts daily`): **timeline-parse only, no media.** It
  fetches comments, parses the fan timeline into songs (`analyzers/comment_timeline.py`), matches each
  by title/artist against the catalog (`analyzers/identify.py`), and writes `performances` to Supabase
  (`db.py`). It does **not** download HLS, run `inaSpeechSegmenter`, or STT — those live only in the
  manual CLI now. A VOD without a timeline is marked `manual` and left for local processing.
- **YouTube compilation pipeline** (`youtube_pipeline.py`, driven by `soopts youtube-upload`, once a
  day): the only path that *produces* media. It takes one fully-verified VOD, builds a 1080p
  compilation of its song spans (`export/video.py`) and uploads it unlisted (`export/youtube.py`).
  Additive and isolated — `batch.py` is imported one-way for shared helpers and never modified.
- Shared low-level helpers that these entry points need (e.g. `collector/media.py`'s `split_by_part`)
  live in the module layer, not in `cli.py`. The manual CLI (`songs`/`clips`) still uses the download/
  segment/STT helpers; the batch path no longer touches them.
- **Local processing of no-timeline VODs** — a `manual` VOD is analyzed locally with
  **`scripts/analyze_vod.py`**, then recorded via **`soopts ingest <id> spans.json`** → `batch.ingest_vod`.
  - `analyze_vod.py` downloads the VOD parts (multi-part safe, offsets from `meta.parts`, cached in
    `work/` so it survives teardown + resumes), extracts audio, and Whisper-transcribes the **whole VOD**
    into a resumable per-chunk cache (rotating `GROQ_API_KEY`/`_2`/`_3` when a key saturates). You read
    `work/{id}/transcript.txt` to find the BJ's solo full songs + timestamps (distinguishing them from
    game talk / intro BGM by context). Proven on an 11.6h/4-part VOD on one key. This replaced the
    segmenter (full_sweep), which false-positived on game BGM.
  - `soopts ingest` then takes the song spans (`{"songs": [{start_s, end_s, title?, artist?, lyrics?}]}`),
    matches each against the catalog (reusing `resolve_song_match`/`identify_song` via the shared
    `_record_songs` core), records `performances`, and promotes the VOD out of `manual`. It **writes to
    the DB** (unlike `songs`/`clips`, local files only). Unmatched titles land as `needs_review` for a
    human to resolve in the review UI.

### Config system (`config.py`)

One dataclass per concern (`Endpoints`, `CollectorConfig`, `AudioConfig`, `SttConfig`, `ClipConfig`,
`YouTubeConfig`, `VideoConfig`,
`StationConfig`, `CommentConfig`), assembled into `Config`. `load_config()` reads `soopts.toml` and
merges only the keys present per section (`_build_section` drops unknown keys) — so partial overrides
in `soopts.toml` don't require repeating every field. `work_root` can also be overridden via CLI flag.

### Work directory as cache (`paths.py`)

Every VOD gets `work/{vod_id}/` (`WorkPaths`): `meta.json`, `chat.jsonl`, `raw/` (chat XML cache),
`audio_segmentation.json` (expensive STT segmentation cache), `songs.json`/`songs_{id}.txt`, and
`clips/` (downloaded region files — inputs to boundary-detection and STT, not media output).
Steps check these files before re-fetching/re-computing; `--force` bypasses the cache. The batch
pipeline uses the exact same layout, but treats it as a pure cache — the truth is Supabase (see below).

**Multi-part VODs (`split_by_part` / `download_span` in `collector/media.py`).** A VOD's HLS comes
as one m3u8 per part (`meta.parts` gives each part's duration + global offset). A requested region
can straddle a part boundary, so `split_by_part` (pure) returns **one span per part touched**, and
`download_span` downloads each and joins them. Do not map a region to a single part: the old
`map_to_part` clamped the end into the starting part, so a straddling region came back silently
truncated — 198797609's closing song sat on the 36140s boundary and yielded 3 seconds of audio,
which Whisper turned into English hallucinations rather than any visible error. Joining is done by
extracting **audio-only ADTS and concatenating bytes**, not by ffmpeg's concat demuxer with
`-c copy`: each part's fMP4 carries its own `baseMediaDecodeTime`, so a copy-concat lands the second
piece at its original timestamp (a 390s region became an 18308s file with the tail effectively gone).
Dropping video costs nothing — every downstream consumer (WAV extraction, segmenter, STT) reads
audio only.

**Part durations arrive in milliseconds, and the unit is decided per response, not per value**
(`parse_meta_response`). The old per-value guess ("> 100000 means ms") read a sub-100-second part as
seconds — `92000` ms became 92000 s — so every later part's offset jumped ~25 h and each comment `start_s`
past it cut audio from the wrong part (179806825, 176606647; `verify-parts` flagged them as `✗ 보고 92000s
vs 실제 92s`). A short *last* part only inflates `total_duration` (seen on three already-uploaded VODs,
whose clips were therefore unaffected). If any value in the response is clearly ms, all of it is.

**A slice never starts exactly where you asked, so `download_span` returns `lead_s`.** Segments are
only fetchable whole, so the file begins at the segment containing the requested start — up to one
segment (~6s) early. Treating file `t=0` as the requested time skewed every absolute timestamp by
that much (measured: sliding the request window by 1s moved the same utterance by 1s, a 6.9s spread
across four windows; with `lead_s` applied it drops to Whisper's own ~1.9s variance). Callers must
subtract it: `cmd_transcribe` converts with `ds - lead`, `_produce_clips` passes
`media_offset = ds - lead`. **Compensate in the arithmetic, don't seek past it** — ffmpeg's *input*
`-ss` snaps back to a keyframe (segment boundary, effectively 0 here), so skipping `lead` inside the
file silently does nothing. `lead_s` is returned on cache hits too (`slice_lead_s` re-reads the
playlist, which is `lru_cache`d per URL) — timestamps must not depend on whether the slice was
cached.

### Lazy imports for heavy/optional dependencies

`inaSpeechSegmenter`, `supabase`, `groq`, `rapidfuzz`, and the `google-*` YouTube client are
**only imported inside the functions
that use them**, never at module top level.
This keeps `import soopts` cheap and lets `pyproject.toml`'s optional-dependency extras (`audio`, `stt`,
`batch`, `youtube`) actually be optional — a plain `pip install soopts` with no extras can still run
`collect`. Preserve this pattern when adding new functionality that touches one of these libraries.

### The Supabase boundary (`db.py`)

`db.py` is the *only* module that talks to Supabase. The schema (`vods`, `performances`, `song_aliases`,
and the `songs` catalog) is owned by a separate private repo (`singgyul_sing_book`) — this codebase
consumes it and never creates migrations. **Two DB axes on `performances`:** `identify_status` (which
catalog song: `auto_matched`/`needs_review`/`confirmed`) and `local_review` (local verification state:
`pending`/`verified`/`needs_human`, added 2026-07 for the `vod-review` skill's `perf` stage). `vods.status` and these
two are the state machine — the source of truth, not local files. All machine performances (comment or
local) start `local_review = 'pending'` and pass through `perf` — for comment VODs `perf`'s job is to
fill the song **end** (`daily` writes only the trusted `start`; see North Star below).

Historically this repo never created `songs` rows (unmatched → `needs_review` for a human). That's now
relaxed for **one path only**: the `vod-review` skill's `perf` stage inserts genuinely-new songs as `status='draft'`
via `db.insert_draft_song` (the schema already had `songs.status` with a `draft` value). Drafts stay
distinct from the real catalog until the review UI promotes them to `published`. Nothing else creates
songs; catalog matching (`resolve_song_match`) still only links existing rows.
The old YouTube-era objects were dropped on 2026-07-18 (`performances.youtube_video_id`/`synced_at`/
`clip_status`, the `youtube_deletion_queue` table) once both repos had stopped referencing them.
The 2026-07 compilation-upload path added three *new* columns, unrelated to those:
`vods.youtube_url`, `vods.youtube_status`, `performances.youtube_url` (all `text`) — see
"The YouTube compilation path" below.
`song_performance_counts` was recreated without its `youtube_video_id IS NOT NULL` filter — every
performance is now reachable via deep link, so the old "only count uploaded ones" condition no longer
made sense (3 songs → 47).

### Volatile-runner design (`batch.py`)

GitHub-hosted runners don't persist disk between workflow runs, so no pipeline stage may depend on
files surviving between `daily` invocations. The truth is Supabase: `vods.status` for how far a VOD
got, and one `performances` row per detected song (`start_s`/`end_s`/`identify_status`). Local `work/`
files are a cache that may vanish at any time. Don't reintroduce state that only lives on the runner's disk.

The deliverable is the **timestamp**, not a media file. `song_link(cfg, title_no, start_s)` builds the
SOOP deep link that viewers actually follow, computed from DB columns alone — nothing is uploaded
anywhere, so there is no per-song artifact to keep in sync or clean up.

**The batch path touches no media at all.** Since the runner only parses the comment timeline and
writes DB rows, there is no download, no `inaSpeechSegmenter`, no STT, no ffmpeg on the `daily` path
— a run is comments-fetch + Groq-identify + DB-write, on the order of seconds per VOD. `daily.yml`
installs only `.[batch]` (no `audio`/`stt`/ffmpeg/yt-dlp). The HLS downloader + segmenter + Whisper
still exist for the **manual CLI** (`songs`/`clips`) and are lazy-imported there.

A run killed mid-VOD (timeout, cancel, runner reset) leaves `vods.status = 'pending'` because
`mark_vod` never runs. `select_targets()` therefore treats **both** `failed` and `pending` as
retryable. Any `pending` seen at selection time is necessarily stale: `concurrency: soopts-daily`
forbids overlapping runs, and within one run selection happens once, before processing.
Because retries are routine, **reprocessing must be idempotent**. `insert_performances` upserts on
`(vod_id, start_s)` with `ignore_duplicates`, and `_process_vod` calls
`clear_machine_performances()` first to drop the previous run's rows for that VOD. Rows with
`identify_status = 'confirmed'` are spared — a human decided those and the machine cannot recreate
them. Before this, every reprocess appended a fresh copy of each span (201142227 ended up with two
sets of identical `start_s`/`end_s`).

Retrying `pending` bumps `retry_count` inside `select_targets` — `mark_vod` only bumps it on
`failed`, so without this a VOD that kills the runner every time would never reach `MAX_RETRIES`
and would block the queue forever.

Every row `select_targets` returns must carry the **same keys** (`_vod_row` enforces this).
PostgREST builds the column list from the union of keys across the batch and writes an explicit
NULL wherever a row lacks one — so mixing a retry row (rich, straight from `select *`) with a new
row (sparse) made `retry_count` NULL on the new row and Postgres rejected the whole batch with
`23502`. Never build the upsert dicts per-row-shape.

### Candidate detection (`_find_candidates`, `_process_vod`, `analyzers/comment_timeline.py`)

The runner enumerates a VOD's songs by **marker-parsing the fan comment timeline** — no LLM, no
media. `parse_song_timeline()` (pure, regex) pulls lines of the form `HH:MM:SS 🎤 아티스트 - 제목`.
Only the **🎤** marker counts — it means the BJ actually sang. `🎵/🎶` (guest/collab/concert
performances, or clip references) and **icon-less** lines (older timeline format) are deliberately
**not** counted: whether they're a real BJ performance is ambiguous, and a wrong guess just adds
noise. Clip/teaser references (`편집본`/`클립이슈`/`티저`/`뮤비`/…) are denylisted.

**Crew performances are denylisted too (`_CREW_NAMES`).** Fans write 🎤 to mean "actually sang",
which includes *group* numbers — `🎤 바보즈 - Pretty Girl(카라)` (sync-room trio). The goal is songs the BJ sang **alone**,
so a crew name in the **artist slot or a `[tag]`** (`[바보즈 불러놔] 트와이스 - …`) drops the line.
Only those two positions are checked: parentheses always hold the *original* artist
(`릴파ver - LADY(요네즈 켄시)`), so a crew name there means the song is originally the crew's — not
that the crew performed it. (The artist slot itself means different things per marker: under 🎤 it is
whose *version* the BJ covered, under 🎵 it is the person who performed — `🎵 베베리 - 메가피스
하모니(하데스)` is another streamer's guest spot, which never reaches this check.) Keep the list to stable
team names; ad-hoc concert permutations (`챈솜초띵`/`솜띵`) are unbounded and are written 🎵 anyway.
A new crew leaks group songs until it's added here — `vod-review`'s `audit` stage is the backstop. The reverse error
(BJ solo-covering a crew's own song gets dropped) is generally accepted — this repo prefers
missing a song over recording a wrong one — **with one carve-out: the BJ's own group name `하데스` is not a
crew signal in the artist slot** (2026-09). The BJ often sings the group's `메가 피스 하모니` alone as a closing
song, fans write it `🎤 [방종곡] 하데스 - 메가 피스 하모니`, and dropping it didn't just lose a song: a VOD whose
only 🎤 line was that one fell into `manual`, the most expensive queue (185845199, 185242865). The cost is that
a crew song-polishing line like `🎤 [성공] 하데스 - 낭만 한도 초과` now gets recorded, and `perf`'s transcript
check (is it the BJ alone?) catches it. In **section headers and `[tags]`** `하데스` still drops lines
(`_CREW_CONTEXT_NAMES`): under a `🎵 하데스 싱크룸` header every line names the original artist, so the line
alone can't reveal a group number.

**BJ-inclusive x-joins are collabs (`_BJ_NAMES`, `_is_bj_collab`).** `🎤 띵귤x리리스x유나기x헤스 - Hype Boy` is a
sync-room group number, and 175737949 recorded seven such lines as solos. The rule fires only when one of the
x-joined names is the BJ's — a bare "contains x" rule would drop original collab credits like
`🎤 아이유x오혁 - 어른`, since under 🎤 the artist slot is whose version was covered. Guest-only duets
(`리리스x헤스`) and guest solos (`🎤 리리스 - …`) still get through — guest names are unbounded — and are left
to `perf`.

`timeline_songs_to_spans()` turns each 🎤 song into a span with `start = timestamp` and **`end = start`
(a 0-length sentinel meaning "end undetermined")**. `_record_songs()` matches each by title/artist
(`resolve_song_match`) and writes `performances` with `local_review = 'pending'`. This replaced the old
Groq `extract_song_timeline` (missed songs — 201933359 got 2 of 12) + per-region download +
`inaSpeechSegmenter` + Whisper + Groq lyric-guess pipeline.

**North Star — `start` is the truth (comment/`daily`), `end` is decided locally (`perf`).** The fan's
`start = timestamp` is used verbatim and *never* corrected (a human wrote it — always accurate, even
where they marked a song's hook rather than its first note, so a clip may start mid-song — accepted).
But the **end** of a song can't be known from the comment: the old "next song start, capped 6 min" was a
bad clip boundary (whole inter-song chatter). So `daily` writes only `start`, leaving `end_s = start_s`
(sentinel), and the real end is filled by the **`perf` stage** (transcribe forward from `start`, find
where the vocals stop). `end_s` is `NOT NULL`, so the sentinel is `start_s` rather than NULL;
`plan_songs` drops `dur <= 0`, so a sentinel-end performance is never buildable until `perf` fills the
end — a **pull model**: only VODs a human has finished (end set → `local_review = 'verified'`) reach the
YouTube gate. A comment song whose title didn't match the catalog is `identify_status = needs_review`
and also stays blocked until a human resolves the match. So `perf` now runs for **all** pending
performances — comment VODs (to fill the end) and local-ingest VODs (to confirm the human's span).

**No timeline (0 🎤 songs) → `manual`, not processed.** `_process_vod` returns `{"no_timeline": True}`
and `run_daily` marks `vods.status = 'manual'`. This covers game-only streams, all-🎵 concert VODs,
and old icon-less timelines alike — anything the marker parser can't confidently read goes local.
`manual` is terminal for the queue: `fetch_retryable` pulls only `failed`/`pending`, and
`select_targets` skips any title_no already in `existing_by_no`, so a `manual` VOD is never retried
or re-picked. A human processes it locally (`analyze_vod.py` → `soopts ingest`), promoting it to `analyzed`/`done`.
Reprocessing is idempotent: `clear_machine_performances()` drops the prior run's rows (sparing
`confirmed`) before re-inserting.

**Not every `manual` VOD is song-less — some are a whole 노래뱅 the marker rule couldn't see.** Fan
notation is not uniform: a timeline that lists *only* songs (no 🍊/💬 chatter lines) may mark every
one of them 🎵, so the 🎤 count is 0 and the VOD is filed `manual` with a full solo set inside
(measured: `202567837` carried **24 solo songs, all written 🎵**, recovered 2026-08-02). The tell is
the **artist slot**: original artists (윤하/아이유/…) → the BJ's own set; another streamer's name
(`🎵 솜주먹 - …`) → a guest/노래배틀 clip, not a target. So the `ingest` stage reads the comments
*before* the (tens-of-minutes) full transcription — see `.claude/skills/vod-review/ingest.md`.

**Auditing processed VODs — the `vod-review` skill's `audit` stage, not code.** The 🎤-only rule is
safe (no false positives) but incomplete: a 🎤+🎵 mixed VOD records only its 🎤 songs and is marked
`analyzed`, so the 🎵 ones are silently missed. Deciding whether such a VOD (or a game/chat/teaser
timeline) was handled right is a judgment call, so it lives in the skill, where **Claude reads the raw
comments and decides**. Code only exposes deterministic primitives the skill orchestrates:
- `soopts vods --status analyzed,done --json` (`db.fetch_vods_by_status` + perf counts) — worklist.
- `soopts comments <id> --json` (`fetch_comments`, no Groq) — raw comments, the judgment input.
- `soopts set-manual <id> [--clear-machine]` (`batch.set_vod_manual`) — apply one Claude-approved
  decision: clear machine `performances` (sparing `confirmed`) and set `status = 'manual'`.

The skill never applies destructive changes without user approval. Don't re-add a code-based `recheck`
that auto-judges and deletes — that's what this replaced.

**Local review — one skill, `.claude/skills/vod-review/`, three stages.** All human-run; the headless
`daily` runner can't call skills. A single router skill (`/vod-review`) shows the queue and dispatches
by DB state to one of three stage files (progressive disclosure: `SKILL.md` holds the router +
shared "what is a BJ solo full song" judgment rule; each stage's procedure lives in its own file):
- `audit.md` — audit VOD-level classification against raw comments (above); no media. `analyzed/done`
  VODs → catches missed songs / crew false-positives / misclassification → `keep` or `to-manual`.
- `ingest.md` — process `manual` VODs: `analyze_vod.py` full transcript → Claude picks BJ solo full
  songs → `soopts ingest`. The heavy stage (full-VOD transcription).
- `perf.md` — **re-verify + enrich recorded performances** (the `local_review` axis). Per performance
  it re-transcribes the `[start_s, end_s]` segment and Claude checks: real song? BJ solo? boundaries
  right? then fills accurate lyrics/title, links `song_id` (or inserts a `draft` song), and sets
  `local_review = verified` (all good) or escalates via `identify_status = needs_review` (real-song/BJ
  doubt or unidentifiable). Same code-does-I/O, Claude-decides split across all three stages.

These stages form one pipeline: `daily` output → audit triages `analyzed/done` (may push to `manual`)
→ ingest recovers `manual` into `analyzed` → perf verifies every `local_review = pending` performance.
Consolidated 2026-07-23 from three separate skills (`vod-audit`/`manual-ingest`/`perf-review`).
**`perf` runs for every pending performance** — for comment VODs its main job is filling the song `end`
(`daily` left it as the `start_s` sentinel); for ingest VODs it confirms the human's span. `start` is
never moved on a comment VOD (it's the trusted fan value).

Primitives these stages orchestrate (all in `cli.py`/`db.py`, no Groq except match/transcribe):
- `soopts perfs [--identify S] [--local S] --json` (`db.fetch_performances`) — performance worklist.
- `soopts transcribe <vod> --start --end [--lang] [--segments [--save F]]` — download+Whisper just that
  segment; `--save` also writes the `[{start,end,text}]` segments to a file for `--lyrics-from`.
- `soopts match-song --title --artist [--lyrics | --lyrics-from F --start-s --end-s]` (`resolve_song_match`)
  — catalog lookup → song_id/null.
- `soopts add-song --title --artist [--lyrics | --lyrics-from F --start-s --end-s] [--status draft]`
  (`db.insert_draft_song`) — new draft song. Refuses if a row with the same title key
  (`normalize_title_key`: bracketed credits/spacing/punctuation stripped) exists — `--force` skips only
  the lyrics guard; `--new-version` is required for a same-title row, and is only for a fan-credited
  different-artist cover or a true homonym. Without fan credit the existing row *is* the BJ's version
  (2026-12: `휘파람/블랙핑크` draft duplicated the sing-book `휘파람/선우정아`).
- `soopts set-perf <id> --lyrics-from F/--title-guess/--song-id/--identify-status/--local-review/--start-s/--end-s`
  (`db.update_performance`) — apply the verified/enriched fields. `--lyrics-from` cuts the song span (this
  request's `--start-s/--end-s`, else the row's current ones) out of a saved segments file.

**Lyrics never pass through the model's own output (`--lyrics-from`, `analyzers/segments.py`, 2026-09).**
The stages used to have Claude type `--lyrics "<가사>"` itself, and to fix Whisper's mishearings it
reconstructed the published lyrics from memory — reproducing copyrighted lyrics verbatim, dozens of words
per song. The API's output content filter blocked those responses and killed the run (twice in one
backfill, both right before a lyric-bearing `set-perf`). So lyrics now flow file → code → DB: `transcribe
--segments --save` persists the segments and `--lyrics-from` slices the span, leaving only ids and seconds
in the model's output. Segments are picked by **overlap**, not containment, so a first/last line whose
segment straddles the span edge isn't lost. The stored value is the transcript as heard (mishearings
included), not the published lyric — acceptable because `performances.lyrics_snippet` is read nowhere in
this repo except the `has_lyrics` flag, and the local-ingest path already stored transcript text.
`--lyrics` still exists but the skill doesn't use it; evidence in reports is seconds + non-lyric speech.

### VOD selection (`_select_vods` in `batch.py`, `select_targets` in `db.py`)

Priority is **retry > new > backfill**, with no floor — SOOP list expiry is the natural bottom.

`fetch_retryable()` pulls `failed`/`pending` rows (under `MAX_RETRIES`) straight from the DB, so a
`pending` that scrolled out of the recent-list window still gets retried — the old fixed
`count * 3` window silently stranded them. New and backfill both come from paging the SOOP list
newest-first via `iter_vod_pages()`: `_select_vods` keeps paging and skipping already-processed VODs
until it has `count` targets or the list runs out, so when the newest are all done it walks backward
into history automatically. No separate "new vs backfill" branch — newest-first traversal makes that
ordering fall out. `select_targets` is the pure core (retry list + candidate list → picks); the impure
paging loop lives in `batch.py` to keep `db.py` Supabase-only and `vod_list.py` SOOP-only.

**Cooldown — VODs younger than `station.min_vod_age_days` (7) are not candidates.** A fan timeline
doesn't exist right after a broadcast, and processing early is irreversible in both directions:
0 🎤 songs → `manual` (dumped into the most expensive human queue, full local transcription), and a
half-written timeline → only those songs recorded, VOD marked `analyzed`, the rest silently lost.
Neither state is ever re-processed automatically (`fetch_retryable` sees only `failed`/`pending`,
and `select_targets` skips anything in `existing_by_no`). `cooldown_cutoff()` computes the boundary
date in **KST** — `broadcast_date` comes from SOOP's KST `reg_date` while the runner is UTC, so a
UTC-based date is off by one on the 04:00 KST run. Retries are exempt (already-committed work;
blocking them would wedge the queue), and a candidate with no `broadcast_date` is not filtered.
Throughput is unaffected: the paging loop just walks further into history to fill the slots.

### Quality gate (`quality_warning`)

`quality_warning` measures the STT success rate (`stt_ok / stt_attempted`) and raises below
`cfg.stt.min_success_rate`. With the batch path no longer running STT, `stt_attempted` is always 0 on
`daily`, so the gate is a no-op there — it's kept (harmless) for the manual CLI and any future audio
path. Every timeline song carries a title/artist hint, so batch auto-matches are all `hint_available`
and `lyrics_only` stays 0 by design.

### GitHub Actions workflows

- `verify-env.yml` (manual): confirms SOOP's API/streams are reachable from a hosted-runner IP before
  relying on `daily.yml`. If it starts failing, only `runs-on` needs to change to a
  self-hosted runner — nothing else.
- `daily.yml`: scheduled every 6h — 4×/day (10/16/22/04 KST) — + `workflow_dispatch`. One VOD per
  run (`daily_vod_count = 1`); throughput is raised by narrowing the schedule, not by bumping the
  count, so the "one VOD per run" failure isolation (a killed run costs at most one VOD) holds. It pipes
  `soopts ... | tee *.log` and relies
  on the exit code to detect failure — any `run:` step doing this **must** start with
  `set -o pipefail`, or a crash in `soopts` gets masked by `tee`'s always-zero exit status (this has
  bitten this repo once already).
- `youtube.yml`: twice a day, 12h apart (01/13 KST) + `workflow_dispatch` (`title_no`, `dry_run`).
  Two runs kept far apart (plus the per-run random 10–30 min jitter) to avoid a bot-like upload
  cadence; a run with no eligible target just idles, so the ceiling stays 2 uploads/day. The **only**
  workflow that touches media — it installs `ffmpeg`/`fonts-nanum`/`yt-dlp` and builds a 1080p
  compilation, so it gets `timeout-minutes: 240` and `--work-root "$RUNNER_TEMP/..."` (the runner
  root's 14 GB is not enough; `$RUNNER_TEMP` has ~70 GB). Separate `concurrency: soopts-youtube` so
  it never blocks `daily`. Same `set -o pipefail` rule applies.

### The YouTube compilation path (`youtube_pipeline.py`, `export/video.py`, `export/youtube.py`)

One VOD per day is turned into a single compilation video of its song spans and uploaded
**unlisted** — one shot, no second step. This is a separate track from `daily` — `batch.py` is
untouched and imported one-way for shared helpers.

**Selection is "every song is finished, or the VOD waits."** `select_youtube_target` (pure) takes
`analyzed`/`done` VODs with `youtube_status IS NULL` and requires **all** performances to have
`identify_status in (auto_matched, confirmed)` **and** `local_review = 'verified'`; newest
`broadcast_date` first (tie broken by larger `soop_title_no`). One unfinished song blocks the whole
VOD — a wrong title becomes a chapter
name in a video that cannot be taken down (see below). `youtube_block_reason` returns *why* a VOD was
rejected, which is what `--title-no` reports.

**The clip-ban registry (`clip_bans.toml`, `clip_ban.py`, added 2026-09).** The BJ sometimes declares
a song — or a whole broadcast — off limits for redistribution, either as a `[클립금지]` tag in the fan
timeline or out loud in the stream (heard in the `perf` stage's transcript). That is a human judgment,
so code doesn't detect it; it only reads a committed ledger of `[[vod]]` / `[[song]]` entries, each
carrying a mandatory `reason` plus a quoted `evidence` line. `parse_clip_bans` rejects an entry with no
reason — a ban you can't later re-judge is worse than none, and a typo silently dropping a row would
publish a video that can't be taken down. **Only the YouTube gate consults it**: the deliverable is the
SOOP deep link, and what the BJ blocked is the *video*, so `parse_song_timeline` still records those
songs and `performances` keeps them. `youtube_block_reason(vod, perfs, bans)` reports a **VOD-scope**
ban (`[[vod]]`) **before** any incompleteness reason (incompleteness is temporary; a ban is permanent).
A **song-scope** ban (`[[song]]`) does *not* block the VOD (changed 2026-09): `split_banned_perfs`
drops that one performance from the build input and the rest of the VOD uploads without it. The old
"one banned song blocks its whole VOD" rule was too expensive — 11 banned songs were holding back 10
VODs and 165 songs, most over a single fan `[클립금지]` tag — and its stated reason (dropping a song
would shift every later chapter and `?t=` offset) did not match the code: `build_vod_video` accumulates
each offset from `ffprobe` on the clip it actually produced, so removing an input song just renumbers
the rest. A banned song never reaches `placements`, so it gets no `performances.youtube_url`, and its
row (with the SOOP deep link) is untouched. If *every* song is banned the gate blocks the VOD again —
there would be nothing left to build. `_pick_target` loads the ledger once and passes it down both paths, including
`--title-no`: the hand-specified path is exactly where a mistake happens. Before this, bans were
expressed by borrowing unrelated fields (`identify_status='needs_review'` per song,
`youtube_status='no_songs'` per VOD), which a later reader can't tell apart from "identification isn't
finished". A DB column would be cleaner but `vods`/`performances` are owned by `singgyul_sing_book`.
`soopts clip-bans` prints the ledger; entries are added by editing the file by hand (an auto-add
command would accumulate rows with no evidence).

**`vods.youtube_status` is the queue marker** (`NULL`→`uploaded`, or `no_songs`). Selecting on
`youtube_url IS NULL` instead would deadlock the queue: a VOD whose build yields zero usable clips
would stay NULL and be re-picked every day forever. Rows written before 2026-07-23 carry
`uploaded_private` from the old private-then-publish flow.
The same deadlock applies to any *permanent* build failure, so the part-offset gate
(`assert_parts_aligned` → `PartsMisalignedError`) sets **`blocked_parts`** instead of leaving NULL —
181339925 was re-picked and failed three runs in a row, holding back every older VOD. A human runs
`soopts verify-parts`, and resets it to NULL to retry. Other failures still leave NULL (retry tomorrow).

**Omitted-part gate is per song, not per VOD.** When SOOP's meta drops parts at ≥2 places
(`file_order` [1,3,5,7]), the missing total can't be split between them — but a part *before the
first* gap (adds 0) or *after the last* gap (adds all of it) still has an exact offset. Only parts
between gaps are uncertain (`omitted_parts_gap` → `uncertain_parts`), and the build aborts only if a
song's padded span touches one of them.

**Per-song links.** After upload, each performance gets
`youtube_url = https://youtu.be/{id}?t={offset in the compilation}`. Offsets exist only on the runner
that built the video, so they are written immediately after upload. Uploading unlisted (rather than
private) is what makes that safe: the link is live the moment it is stored, so the consuming app can
use `performances.youtube_url` directly with no visibility gate.

**Account-suspension defenses are load-bearing, not decoration.** The upload account was suspended
2026-07-18 (hypothesis: bot-like cadence + read/modify/delete API abuse). So `export/youtube.py`
calls exactly two YouTube APIs, both inserts: `videos.insert` and `playlistItems.insert`.
`videos.list`, `search.list`, `videos.update`, `videos.delete`, `playlists.insert` and
`playlistItems.list`/`.delete` are deliberately absent (`test_youtube.py` asserts they stay absent),
there is no
retry wrapper (failure → Slack + exit; the NULL marker makes tomorrow's run retry), and the workflow
sleeps a random 10–30 min on schedule. Nothing can be edited or taken down after the fact, so
"don't upload it wrong" replaces "fix it later" everywhere in this path — that is the reason the
selection rule is as strict as it is. A human fixes mistakes in YouTube Studio, not through code.

**The channel playlist (`youtube.playlist_id`, added 2026-08-14).** Uploads are `unlisted`, so they
never appear in the channel's public video list — a playlist is the only browsable index of them, and
an unlisted video inside one plays fine for anyone with the playlist link. So after a successful
upload, `add_to_playlist` appends the video (`playlistItems.insert`, 50 units, exactly once per
upload — no dedup `list` call is needed because `youtube_status` already forbids re-uploading a VOD).
This does not weaken the defense above: it never touches the uploaded *video*, and the cadence is
unchanged. Three constraints hold it in place:
- **It runs *after* `mark_youtube_uploaded`, and its failure never propagates** (`_add_to_playlist`
  logs + Slack-warns and returns). Before the DB write, a playlist error would leave
  `youtube_status` NULL and tomorrow's run would upload a duplicate that cannot be deleted. The
  playlist is cosmetic and a human fixes it in Studio in a minute; the upload's success is not.
- **Creating the playlist and back-filling old videos are Studio jobs, not code.** `playlists.insert`
  is not implemented (the ID is configured by hand), and back-filling the pre-existing uploads by
  firing dozens of `playlistItems.insert` in a row is precisely the bot-like burst that got the
  account suspended. An empty `playlist_id` (the default) simply skips the step.
- **The ID comes from `SOOPTS_YT_PLAYLIST_ID`, not `soopts.toml`.** This repo is public and the
  playlist is unlisted, so its ID *is* the access control — `load_config` lets that env var override
  the field, and `youtube.yml` injects it from the `YT_PLAYLIST_ID` secret. It's the only config key
  with an env override; the rest stay toml-only.

**Video build gotchas** (`export/video.py`):
- **Never use `download_span` here.** Its multi-part join extracts audio-only ADTS and drops video
  (that path feeds STT). Use `split_by_part` → `download_slice` per span → re-encode per span →
  one final concat; re-encoding also resets the fMP4 `baseMediaDecodeTime` that breaks copy-concat.
- **`-ss` goes after `-i`.** Input-side `-ss` snaps back to a keyframe (≈ file start for a slice), so
  the segment-boundary `lead` would silently survive and the song would start seconds early.
- **`build_concat_list` writes absolute paths.** The concat demuxer resolves relative paths against
  the *list file's* directory, and the list lives next to the clips — so relative entries came out as
  `work/x/ytbuild/work/x/ytbuild/…` and every input failed to open.
- **Chapter/link offsets come from `ffprobe`, not from the requested `-t`.** A clip that ends early
  would otherwise shift every later chapter.
- **Clip start = `start_s`, always — the fan comment timeline is the truth.** `start_s` is the fan-written
  timestamp; the build cuts there and never second-guesses it. A 2026-07 experiment stored a per-song
  `youtube_start_s` override (the "real" vocal onset found by transcription, since the fan often marks a
  song's *hook* deep into it — part-1 songs of multi-part VODs sat 45–133 s past their first vocal) so the
  video could start at the song while the deep link kept the comment time. It was reverted: transcription
  onset detection was error-prone (a masked first line behind a vocal warm-up fooled it) and the firm rule
  is that a human-written timeline is always correct. So a compilation clip may begin mid-song where the fan
  marked the hook — that is accepted, not a bug.
- **Clip end = the `perf`-filled `end_s`, never the `daily` sentinel.** `daily` writes `end_s = start_s`
  (comment can't tell where a song ends); `plan_songs` drops `dur <= 0`, so a comment VOD is unbuildable
  until the `perf` stage transcribes forward and sets the real end. Only fully-`perf`'d VODs (every song
  `verified` with a real end) pass the YouTube gate — a **pull model**, no auto-rollout.
- **Intro/outro padding (`video.intro_lead_s`/`outro_tail_s`) is build-only cosmetics, not the span.**
  `padded_bounds` widens each clip by `intro_lead_s` up front (clamped at 0) and `outro_tail_s` at the
  end — `split_by_part` clamps a tail past the VOD/part end. **`intro_lead_s` defaults to 0** and
  `outro_tail_s` to 7, so a `perf`-tightened `end_s` doesn't clip the final note but no artificial intro
  is added. The DB `performances.start_s`/`end_s` stay untouched; only the video clip and its
  `?t=`/chapter (the padded clip start) get the tail. Keep presentation padding out of the verification
  stages — the render layer owns aesthetics, not correctness boundaries.
- **The overlay is two auto-sized ribbons, not a fixed panel.** Song titles vary wildly in length, so
  each line gets `drawtext`'s own `box` (which hugs the text) instead of a `drawbox` panel with a
  guessed width. The left accent bar is drawn *after* the ribbons — drawn first, the ribbon boxes
  cover it. Songs are concatenated back to back; there is no title card, so `ClipPlacement.offset_s`
  is both the chapter start and the `?t=` target.
- **`assert_drawtext_available()` + `resolve_font()` run before any download.** Per-song exception
  handling (one bad song must not kill a 30-song build) otherwise swallows every encode failure and
  the run looks like "0 songs, no reason". johnvansickle's static ffmpeg advertises
  `--enable-libfreetype` but ships no `drawtext`; a missing CJK font renders 두부 — both must fail
  loudly and early, before gigabytes are downloaded.

**Description chapters.** YouTube promotes description timestamps to progress-bar chapters only if
the first is `0:00`, there are ≥3, and each is ≥10 s (`chapters_valid`). Below that the timestamps
still work as click-to-seek, so the description is not changed — the check only drives a log line.
Chapter lines carry `H:MM:SS 제목 - 아티스트` and nothing else; a URL on the same line would become
part of the chapter name, which is why source deep links live in a section below them.

### Testing philosophy

Tests exercise pure functions only — no network, no DB, no ML model loading. One file per module
under test (`tests/test_<module>.py`). Functions that call out to Groq/Supabase are kept
thin and tested by isolating the pure logic around them (e.g. `test_db.py` tests `select_targets`'s
row-filtering logic directly, without touching Supabase; `test_stt.py` passes a fake client object
into `_transcribe_best` to test the language-selection logic without a real API call). Fixtures
under `tests/fixtures/` that capture real SOOP API/chat responses are anonymized (no real viewer
usernames) — keep it that way when adding new fixtures.
