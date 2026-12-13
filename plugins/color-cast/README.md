# Color Cast

Finds the scenes jasna-batch's `--auto-lut` would correct and tags them:

- `Color: warm cast`: a yellow/warm cast that gets a partial white balance and
  Bombadil MIGD-358 (blended by strength),
- `Color: lifted blacks`: milky blacks that get taken down to true black.

In Stash, filter on a tag, check a few by eye, then bulk-add the trigger tag
of a jasna-batch preset that has `--auto-lut`. That one flag applies both
corrections, each only where it is needed.

The measurement is jasna-batch's own (`jasna_batch_lut.measure`), imported from
the jasna-batch plugin folder. The tags therefore always agree with what
`--auto-lut` will do. It looks at 80 frames spread over the video:

- **warmth**: ln(R/G) − ln(B/G) of the brightest unclipped, not strongly
  saturated pixels (walls, sheets, clothing).
- **skin**: median ln(R/G) of skin-like pixels.
- **black floor**: video luma of the darkest 1% of each frame (16 is true
  black), the 10th percentile over the frames.

From warmth 0.12, jasna-batch 0.23 takes 55% of the measured cast out with a
white balance (blind A/B, 2026-12-13), so `Color: warm cast` goes on every
scene from warmth 0.12. On top of that, MIGD-358 colour strength =
ramp(warmth 0.06 → 0.18) × ramp(skin 0.30 → 0.28). *Minimum Blend* tags only
scenes whose MIGD strength is at least that, and then the white balance is not
counted. KISD-019 measures warmth 0.26 and
skin 0.274, so it gets the full LUT.

`Color: lifted blacks` goes on scenes with a black floor of 29 or more, which
`--auto-lut` takes down to 18 with whites kept. Both thresholds come from
blind A/B tests on 2026-12-12. The black fix won 9 of 9 at 30 and above, but
looked artificial on most videos at 24–29, mainly modern releases. The
weakest casts judged (warmth 0.13) were preferred with the LUT, and nothing
weaker was tested.

`Color: orange skin` (optional, on by default) marks scenes that are warm but
whose skin is already red (skin ≥ 0.30). MIGD-358 would make these worse, so
they get the white balance alone (since jasna-batch 0.23; before that, nothing).
After updating, run *Retag From Stored Results*: nothing is measured again.

## Running it per library

Settings › Plugins › Color Cast lists every Stash library with:

- a **Scan** button, which queues *Scan New Scenes* for that library alone, and
- a checkbox. The tasks scan the ticked libraries, or all of them when none is ticked.

PikPak libraries (`/mnt/pikpak/...`) are never read, because PikPak bills
every byte. Each video takes 15–30 s, mostly ffmpeg decoding 80 seeks;
*Worker Processes* (default 4) run at once. Results are stored in
`<stash config>/plugin-data/color-cast/state.sqlite`, and tags are written
every 100 videos. A stopped scan resumes where it left off, and changing
*Minimum Blend* needs only *Retag From Stored Results*.

## jasna-batch sidecars

A `<video>.lut.json` from jasna-batch 0.19 or later beside the video is read
instead of measuring (older ones have no black floor):

- a manual one (`"manual": true`) always, with its own blend deciding the tag;
- an earlier measurement unless you run *Rescan All Scenes*.

With *Write .lut.json Sidecars* on, the plugin writes that file beside every
video it tags, in jasna-batch's format. `--auto-lut` then uses this
measurement instead of measuring again. The setting is off by default, and
then nothing is written anywhere.

## Tasks

| Task | Does |
|---|---|
| Scan New Scenes | measures new or changed scenes in the chosen libraries; re-tags the rest |
| Rescan All Scenes | measures them all again (manual sidecars kept) |
| Retag From Stored Results | tags from stored results after a settings change |
| Remove All Color Tags | drops every `Color: ` tag |

A single scene: `runPluginTask(plugin_id:"color-cast", task_name:"Scan New Scenes", args_map:{mode:"scene", scene_id:"2499"})`.

## Install

numpy in Stash's Python (`requirements.txt`), ffmpeg/ffprobe on its PATH, and
jasna-batch 0.19+ in the same plugins folder (or set `JASNA_BATCH_DIR`).

Tests: `python -m unittest discover -s tests`, from this folder.
