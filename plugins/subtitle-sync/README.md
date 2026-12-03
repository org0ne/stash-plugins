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
   the same code. A copy is every video in its folder named with the code, so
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
5. Copies on the PikPak mount, which is read-only on this host, go up through
   the NAS rclone RC. The mount is refreshed, and the plugin waits until the
   files show in this host's listing before it queues a scan. The CIFS
   listing lags a stat by about a minute.

Copies that share a timeline are matched once, through the cheapest one to
read: a PikPak source and its Jasna restoration last the same, and the NAS
copy is preferred. A NAS copy is decoded whole, which takes seconds. A copy on
the PikPak mount is read in 30 s windows, one every 2 minutes and 8 at a time.
Only where the offset changes between windows is the stretch between them
read in full, to find the cut. That reads about a quarter of the audio and
takes 20-90 s per copy, against 3-4 min for a whole 5 GB file. Each
alignment is kept in `~/.cache/subtitle-sync/alignments.json`, keyed by both
copies' paths and sizes, so the real run after a dry run reads no audio.

An alignment that is not trustworthy is refused. That happens when fewer than
40% of the new copy's stretches are found in the old one, which suggests a
different recording.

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
is not bundled: set its path in the plugin settings.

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

## Tests

    /srv/stash/.venv/bin/python3 -m unittest discover -s tests
