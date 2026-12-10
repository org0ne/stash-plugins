# Subtitle Sync

Re-times subtitles in two situations.

## Carry subtitles to upgraded copies

When jav-scout upgrades a scene, the old copy goes to the trash root
(`z_trash`), tagged `Upgrade: replaced`, and its subtitles go with it. They
are timed to the old copy. The new copy often runs a different length: a
studio intro added or dropped, a scene cut, a bonus clip, or parts split
differently.

**Carry subtitles to upgraded copies** handles each code that has a replaced
scene:

1. It finds the old copy (under the trash root) and every current copy with
   the same code that is watched. Source copies are left out: anything on
   the PikPak mount and anything under the **Source folders** (by default
   `Sorted/Censored` and `Sorted/Web Censored`). They are Jasna's input, so
   their subtitles would never be seen, and every byte read from PikPak
   counts against its monthly download quota. A code whose only current
   copies are sources is skipped until its LTX restoration exists; run the
   task again then. A copy is every video in its folder named with the code, so
   `SOE-368.mp4` and `SOE-368-pt2.mp4` make up one copy even when the second
   part has no code in Stash.
2. It matches the two soundtracks (`align_core.py`). Both are decoded on the
   player's clock: gaps in the timestamps are kept, and Jasna outputs have
   about 2 s of them over 2.5 h. Each 30 s stretch of the new copy is
   looked up in the old one, and runs with the same offset become segments.
   That finds the offset, cuts, extra footage and a slow drift.
3. It moves each cue to where its moment is in the new copy. A cue whose
   moment was cut is dropped, and the log and report count those.
4. It writes `<new stem><suffix>` next to each part, for example
   `SOE-368-pt2.en.srt`, and **never over an existing file**, so a fresh
   WhisperJAV transcript of the new copy wins. It also writes a
   `<stem>-subtitle-sync.txt` report with the segments and cue counts.
Copies that share a timeline (parts of the same length) are matched once,
through the smallest. Copies are decoded whole, which takes seconds on the
NAS. Each alignment is kept in `~/.cache/subtitle-sync/alignments.json`,
keyed by both copies' paths and sizes, so the real run after a dry run reads
no audio.

Before 0.5.0, PikPak copies were matched too, read in 30 s windows. The
carry runs of 12-02 to 12-08 read about 1.3 TB of PikPak files that way,
which is why they are left out now.

### Line-by-line refinement (0.4.0)

The match gives each stretch one straight offset. That is right for big
shifts, cuts and reordered parts. Within a stretch, though, a line can be a
second off where the old copy's timing wanders, and a few seconds off right
next to a short cut, whose edge the match finds only to about 1 s.

So where the new copy differs by more than one offset, each line is looked up
again in the waveform, within 8 s of where the match put it
(`refine_core.py`). This is the method of
[Sushi](https://github.com/tp7/Sushi), ported to numpy:

1. Short lines are grouped with their neighbours.
2. Each group's audio is matched by normalised squared difference.
3. A result is kept only when both halves of the group land at the same place
   too. Otherwise the match's time stands.
4. Lines at either end with an implausible result follow the nearest good one.
5. The shifts are median-filtered, which keeps a step at a cut sharp.

Lines the match drops as cut stay dropped. Sushi on its own never drops a
line, and it cannot find shifts longer than its search window.

Refinement needs both copies' audio whole, at 12 kHz, stored as 8-bit, so a
4 h copy takes about 170 MB.
Matching takes 5-45 s per subtitle file. Results go in
`~/.cache/subtitle-sync/refined.json`, so the real run after a dry run reads
no audio. The **Refine line by line** setting is `auto` (blank) by default:
refine only when the match found more than one stretch. Set it to `always`
or `off` to change that. The report lists how many line groups were found in
the waveform.

An alignment that is not trustworthy is refused. That happens when fewer than
40% of the new copy's stretches are found in the old one, which suggests a
different recording. When the new copy is longer than the old one, only as
many stretches as the old copy's length could fill count (0.4.1): an old copy
that was a short version of a release two or three times as long (MUM-041,
-054 and -065) matched 70-77% of what it could, but only 24-39% of the whole.

Tick **Leave out the fleet's subtitles** to carry only subtitles the
WhisperJAV fleet did not make. The fleet skips a video that already has
`<stem>.<code>.srt`, so carrying its old output would stop it from
transcribing the better copy.

Arguments, for runPluginTask / runPluginOperation:
`{"mode": "carry", "codes": "SOE-368,ABP-849", "dry_run": false}`.

## Re-sync tagged scenes (alass)

Tag a scene `Subtitles: resync`, then run **Re-sync tagged scenes**. Each
subtitle file of the scene is re-timed with [alass](https://github.com/kaegi/alass),
which handles splits. alass works against the reference subtitle
(`<stem>.co.srt` by default) when the scene has one, otherwise against the
audio. The original is kept as `<name>.orig` and the tag is removed. alass
is not bundled: set its path in the plugin settings. Source copies (PikPak,
the source folders) are left out here too, with their tag left on.

## The re-timed tag

Every scene whose subtitles either task wrote or re-timed gets the tag
`Subtitles: re-timed`, created when missing. That includes each part of a
multi-part copy, even a part Stash has without the code. A carry run also tags
a copy that already has the `-subtitle-sync.txt` report of an earlier run, so
copies carried before 0.3.0 get the tag when their code is run again. A dry
run logs how many scenes it would tag. The tag's name is a setting, and
**Leave re-timed scenes untagged** turns tagging off.

## Validation (2026-12-02)

Old WhisperJAV Japanese transcripts were carried to new copies that have a
fresh transcript, and cues with the same text were compared:

- ABS-048 (new copy 46 min longer): median 0.23 s.
- EYAN-031 (old copy 45 s longer at the start, cut at the end): median
  0.21 s. Before the plugin decoded on the timestamp clock, this was 1.1 s,
  growing to 2 s at the end.

Both medians are within the transcripts' own jitter.

## Validation of the refinement (2026-12-05)

Ten upgraded pairs were tested: offsets of 112-1176 s, 2-12 stretches, cuts
of 4-3068 s, reordered parts, one Jasna output, and one AVI with jitter. Each
old subtitle (.co, .qu, .wa or .en) was re-timed onto the new copy several
ways. The results were scored against a fresh fleet transcript of the new
copy (the qwen pipeline without translation), as the share of cues starting
within 0.5 s of a transcript cue.

| pair | match only | Sushi (defaults) | Sushi (wide window) | match + refine (8 s) |
|---|---|---|---|---|
| ABS-026 (4 stretches, +1176 s) | 57.7 | 16.6 | 57.5 | 57.5 |
| SDAB-068 (-112 s) | 79.8 | 9.9 | 79.8 | 79.8 |
| SOE-464 (parts reordered, 51 min cut) | 62.2 | 40.1 | 16.1 | 62.1 |
| EYAN-031 (Jasna, 43 min cut) | 65.7 | 47.8 | 47.8 | 65.5 |
| MKMP-067 (2 stretches, AVI jitter) | 21.4 | 27.0 | 27.0 | 27.0 |
| STAR-499 (6 stretches, 5-7 s cuts) | 59.8 | 61.3 | 61.3 | 64.4 |
| MUM-005 (12 stretches) | 39.7 | 44.5 | 44.5 | 43.8 |
| WHX-042, EBOD-304, ABP-849 | equal | equal | equal | equal |

- Sushi on its own lost track of every shift longer than its window.
- Sushi on its own also placed lines from cut footage anywhere, some of them
  hours past the end of the video.
- The refinement was never worse than the match alone.
- A window of 3 s instead of 8 s missed the 5-7 s errors at short cuts.
- The pairs with one stretch gained nothing, hence `auto`.

## Tests

    /srv/stash/.venv/bin/python3 -m unittest discover -s tests
