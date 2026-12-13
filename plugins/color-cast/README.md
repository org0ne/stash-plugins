# Color Cast

Finds scenes with a yellow/warm colour cast and tags them `Color: warm cast`.
These are the scenes that jasna-batch's auto LUT (Bombadil MIGD-358 blended by
strength) would correct. In Stash, filter on the tag, check a few by eye, then
bulk-add the trigger tag of a jasna-batch preset that has `--auto-lut`.

The measurement is jasna-batch's own (`jasna_batch_lut.measure`), imported from
the jasna-batch plugin folder. The tags therefore always agree with what
`--auto-lut` will do. It looks at 80 frames spread over the video:

- **warmth**: ln(R/G) − ln(B/G) of the brightest unclipped, not strongly
  saturated pixels (walls, sheets, clothing).
- **skin**: median ln(R/G) of skin-like pixels.

Strength = ramp(warmth 0.06 → 0.18) × ramp(skin 0.30 → 0.28). With the
default *Minimum Blend* of 0.5, a scene is tagged at warmth ≥ 0.12 when its
skin is not already red. KISD-019 measures warmth 0.26 and skin 0.274, so it
gets the full LUT.

`Color: orange skin` (optional, on by default) marks scenes that are warm but
whose skin is already red (skin ≥ 0.30). MIGD-358 makes these worse. They need
a cooling correction, which does not exist yet.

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

A `<video>.lut.json` from jasna-batch beside the video is read instead of
measuring:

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
jasna-batch 0.6+ in the same plugins folder (or set `JASNA_BATCH_DIR`).

Tests: `python -m unittest discover -s tests`, from this folder.
