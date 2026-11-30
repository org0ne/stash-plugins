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
  `catalog/` (52 labelled logos, about 600 templates).
- **Ticker rule:** an overlay that no catalog entry matches counts as a possible
  ticker when it is a thin (14-30 px), wide band hugging the frame edge whose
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
- One-off tickers in Latin script, or tickers away from the frame edge, are
  not covered by the rule.
- Thin one-line URL bars can be matched to the wrong *name* (scores under
  about 0.84); the *kind* was right in every case checked.
- Unlabelled on purpose: AMORZ, XVN, digirights, c-girls.tv.

## Tests

`python -m unittest discover -s tests` (from this folder, with the
requirements installed).
