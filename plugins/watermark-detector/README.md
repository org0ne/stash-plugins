# Watermark Detector

Finds burned-in watermarks in Stash scenes. It works only from the preview
clips Stash already generates, so it never reads the video files (safe for
remote mounts) and runs on the CPU at about 0.25 s per scene.

## What it detects

| kind | what | how |
| --- | --- | --- |
| `pirate` | re-encoder and reseller marks: av9.cc, avdvd.tv, casino and chat ads... | catalog |
| `ticker` | "Possible ticker": scrolling Chinese ad bands at the top or bottom edge | rule |
| `studio` | official studio logos: 1pondo, Caribbeancom, Heyzo, Tokyo-Hot... | catalog |
| `stamp` | IPPA certification marks | catalog |
| `subtitle`, `ignore` | spare kinds for your own catalog entries | catalog |

By default only `pirate` and `ticker` are tagged (`Watermark: pirate`,
`Watermark: ticker`). About half of a typical JAV library carries a studio
logo or IPPA stamp, so tagging those is opt-in.

- **Detection:** Stash's preview is 12 short segments from across the video. In
  about 45 sampled frames, edges that stay in the same place are overlays and
  content washes out. Each overlay is fingerprinted and matched against
  `catalog/` (62 labelled logos, about 620 templates).
- **Ticker rule:** an overlay that no catalog entry matches counts as a possible
  ticker when it is a thin (14-30 px), wide band in the top tenth or the bottom quarter of the frame whose
  strokes are mostly horizontal, as CJK text is (Latin text is mostly vertical).
  Ticker text changes from file to file, so templates cannot catch these.
  Bold Latin studio URLs can still pass; add them to the catalog as `studio`
  and the catalog wins.

## Install

1. `<stash python> -m pip install -r requirements.txt` (numpy and
   opencv-python-headless). ffmpeg and ffprobe must be on PATH.
2. Enable the plugin, then run **Scan New Scenes** once to cover the
   existing library. That takes about 20 minutes for 17k scenes with 10 workers.
3. Tick **Detect On Scan** to check new scenes automatically. Scans must
   generate previews.

## How scanning works

Stash runs post hooks synchronously inside the scan, before the new scene's
preview exists. The hook therefore only queues the scene and schedules one
**Process Queue** task. Stash runs jobs one at a time, so that task starts
when the scan, including preview generation, has finished. Results are kept in
`<stash config>/plugin-data/watermark-detector/state.sqlite`:

- **Scan New Scenes** skips scenes already done with the current catalog.
- **Retag From Stored Results** re-applies tags after a settings change
  without analysing anything again.

Tags starting with the prefix (default `Watermark: `) belong to the plugin.
It adds and removes them to match the latest result. Scenes whose analysis
fails keep their tags.

## Thumbnail badge

Tick **Show Thumbnail Badge** to draw a small badge on the thumbnail of every
scene card that carries one of this plugin's tags. The badge names the kinds
("Pirate · Ticker") and is coloured by the most serious one; hover it to see
the logo names. **Thumbnail Badge Corner** (a dropdown in the plugin's
settings) picks the corner: bottom left by default, or bottom right, top
left, top right. Both settings take effect at once, without a reload.

The badge patches Stash's `SceneCard.Image` component, which already has the
scene's tags, so it adds no request per card. It reads the tags, not the
stored results, so a hand-added tag with the prefix shows a badge too.

## Removal method

Tick **Tag Removal Method** to also tag each scene with the tool that can
remove its watermarks (only those of the kinds you tag):

| tag | when | why |
| --- | --- | --- |
| `Watermark: remove with MiniMax` | any of them is see-through | only MiniMax-Remover cleans see-through logos; ProPainter smears them |
| `Watermark: remove with ProPainter` | all of them are solid | both work; ProPainter is a little faster |

Both sit under `Watermark: removal method`. This comes from a removal test on
8 scenes (2026-11-30). In that test MiniMax at 6 steps was 10-30% slower than
ProPainter but needed half the memory.

Whether a mark is see-through is measured from the preview, using only the
frames where the mark is on screen:

- **var**: how much the mark's own pixels change, relative to the scene
  around it. Solid strokes never change; see-through ones change with the
  background.
- **repeat**: how much of the mark repeats pixel-exactly in a frame from
  another part of the video. A solid URL that rotates between a few texts
  changes a lot, but it still repeats.

A mark is see-through when var >= 0.15 and repeat < 0.30. The thresholds were
checked on ~220 overlays of 31 logos. The rule leans towards MiniMax: a solid
mark misread only costs time, but a see-through one sent to ProPainter is
ruined.

Each stored overlay also keeps `on`, the fraction of the preview it is on
screen. Intermittent marks (98Tang ~0.6) can be removed from those parts
only.

The measures were added in 0.3.0. Results from older versions have none, so
run **Scan New Scenes** once after upgrading; it re-analyses the library.

## Growing the catalog

`wm_detect.py` is the command-line tool for labelling new logos:

```
PY=/srv/stash/.venv/bin/python
$PY wm_detect.py scan --random 2000 --out ~/wm --workers 10   # or --tag / --path / --scene
$PY wm_detect.py group --out ~/wm        # open ~/wm/groups.html
$PY wm_detect.py label --out ~/wm 3 "1pondo" studio
$PY wm_detect.py label --out ~/wm --overlay 12597_0 "tora-tora-tora.com" studio
```

Then run **Scan New Scenes** in Stash. A catalog change makes every scene
"outdated", so this is a full re-analysis.

## Known gaps

- Broken previews (under 8 frames, seen on some WMV sources) give no result.
  Regenerate the preview.
- Faint, see-through marks and intro or outro splash cards (on one
  segment only) do not persist long enough and are missed.
- One-off tickers in Latin script, or tickers in the middle of the frame, are
  not covered by the rule.
- Thin one-line URL bars can be matched to the wrong *name* (scores under
  about 0.84); the *kind* was right in every case checked.
- Unlabelled on purpose: AMORZ, XVN, digirights, c-girls.tv.

## Tests

`python -m unittest discover -s tests` (from this folder, with the
requirements installed).
