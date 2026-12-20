# jasna-batch

Queue scenes for an **offline [Jasna](https://github.com/Kruk2/jasna)
restoration by tagging them**, and get the result back into Stash as a new
scene with the original's metadata.

Tag a scene `Jasna-Batch Queue: <preset>`. The plugin submits the scene's file to
[stash-jasna-bridge](https://github.com/org0ne/stash-jasna-bridge), which
runs `jasna --input ... --output ...` with that preset's flags, one job at a
time, on the same GPU as the live JASNA ON stream (the
[jasna-switch](../jasna-switch) player toggle shows `JASNA: BATCH` while a
job runs). When the job finishes the plugin:

1. copies the source folder's sidecars next to the restored file, renamed
   to its new stem (`CODE.en.srt` -> `CODE_LTX_jasna.en.srt`, the
   `-whisper-command.txt`, `.vtt`, `.subtrans`, ...); `fanart.jpg`,
   `folder.jpg`, `cover.jpg`, `extrafanart/`, `.actors/` are copied as they
   are;
2. writes `CODE_LTX_jasna.nfo` from the source `.nfo` with the title marker
   inserted (`Performer - Title` -> `Performer - [LTX] Title`), the extra
   genres added after the last `<genre>`, and the Jellyfin/Kodi leftovers
   stripped (`<art>` with its old absolute paths, `<fileinfo>`, `<resume>`,
   `<playcount>`, actor `<thumb>`s, ...). This is clean_nfo_flexible.py's
   behaviour;
3. writes `CODE_LTX_jasna-jasna-command.txt`: the exact Jasna command, the
   preset, start/finish times, duration, exit code, Jasna version, sizes;
4. scans the new folder. The NFO is complete before the scan, so the
   nfoSceneParser you already run (hooked on scene creation) fills the new
   scene from it as the scan creates it: title, performers, studio, date,
   genres as tags, stash ids. This plugin does nothing NFO -> Stash itself.

The original scene stays where it is (unless you archive it, see
[Archiving restored sources](#archiving-restored-sources)). Its tag moves from
`Jasna-Batch Queue: <preset>` to `Jasna-Batch Status: Queued`,
`Jasna-Batch Status: Processing`, then `Jasna-Batch Status: Done` (or
`Jasna-Batch Status: Failed`, with the reason in the Stash log and the
bridge's job log).

On success the original also gets `Jasna-Batch: Restored - <preset>`. The
plugin never removes it: the status tags change on a re-run or a failed
retry, but this one stays. A scene filter that excludes
`Jasna-Batch: Restored` with sub-tags included leaves everything already
restored out of the next pick. The new scene gets
`Jasna-Batch: Output - <preset>`.

## Tags

Every tag the plugin writes starts with `Jasna-Batch`, so it stays apart
from generic tags such as `Jasna`:

| Tag | On | Set by |
|---|---|---|
| `Jasna-Batch` | (parent of all below) | plugin |
| `Jasna-Batch Queue: <preset>` | source scene | you, to queue it; removed once queued |
| `Jasna-Batch Status: Queued` / `Processing` / `Done` / `Failed` | source scene | plugin, follows the job |
| `Jasna-Batch: Restored - <preset>`, under `Jasna-Batch: Restored` | source scene | plugin, permanent |
| `Jasna-Batch: Output - <preset>`, under `Jasna-Batch: Output` | restored scene | plugin, permanent |
| `Jasna <version>` (e.g. `Jasna 0.13.0`), under `Jasna version` | restored scene | plugin, permanent (0.15.0) |

The version tags are the one exception to the `Jasna-Batch` prefix. The
version comes from the bridge's job record (the same value as the
command sidecar's `Jasna version` line). Copying a source's metadata to a
new scene leaves them out.

The bare `Jasna-Batch: Restored` and `Jasna-Batch: Output` tags go on a
scene only when its preset is unknown: the output file name names no
configured preset, because the preset was renamed or deleted, or the file
was not made by the plugin.

**Upgrading from 0.4.x.** The tags used to be named `Jasna: <preset>`,
`Jasna: Queued` and so on, and `Jasna: Restored`, under `Jasna Batch`. The
plugin's first run renames each to its new name, keeping its id, so its
scenes and any saved filter that uses it carry over. Run **Tag restored
sources** once afterwards: it moves each restored source from the bare
`Jasna-Batch: Restored` tag to the one for its preset, and tags the
existing output scenes. Saved filters on the Restored tag need "include
sub-tags" turned on.

## Where things land

```
{targetRoot}/{source folder name, marker inserted}/{source stem}_{preset}_jasna.mp4
```

For `/lib/Censored/Censored HD/MIGD-100 Rio Hamasaki - Title (2008-02-01)/MIGD-100.mkv`
and preset `LTX` under target root `/lib/LTX`:

```
/lib/LTX/MIGD-100 Rio Hamasaki - [LTX] Title (2008-02-01)/
    MIGD-100_LTX_jasna.mp4
    MIGD-100_LTX_jasna.nfo
    MIGD-100_LTX_jasna.en.srt
    MIGD-100_LTX_jasna-jasna-command.txt
    fanart.jpg  folder.jpg  extrafanart/
```

- **Multi-file folders.** Each Stash scene is one file; tagging one part
  restores that part only, and its output joins the same target folder as
  the other parts (the folder name comes from the source folder). Sidecars
  of the other parts are left alone.
- **Same scene, same preset:** if the output file already exists the scene
  is marked Done and nothing is queued. A different preset gives a
  different stem (`_LTXhq_jasna.mp4`) in the same folder.
- `*.bak` and `.lada_*` are not copied (*Sidecars to ignore*).
- **Pack folders.** A video lying loose in a folder whose subfolders hold
  videos too (a download pack such as PikPak's `My Pack`, or a library root)
  has no folder of its own: its output folder is named after its own stem
  (`[LTX] NITR-078/`), and only its own sidecars (`NITR-078.*`) are copied,
  never the pack's other files or subfolders.
- **No NFO beside the source** (a PikPak download scraped in Stash): when
  the new scene is found, the source scene's metadata is copied to it
  instead (title with the marker, code, date, details, director, rating,
  URLs, studio, performers, groups, the source's tags plus the extra genres,
  and the cover if it has a real one). Only empty fields are filled.

## Cloud sources (PikPak)

The PikPak drive is a Stash library at `/mnt/pikpak`: the NAS runs
`rclone mount pikpak:` with a full VFS cache and shares it read-only over
SMB. Every byte Stash reads there is downloaded, so:

- **Stash's ffmpeg is `stash-ffmpeg-guard.sh`** (Settings > System >
  FFmpeg path). It refuses any ffmpeg run whose input is under
  `/mnt/pikpak/` (and, since 0.30.1, jav-scout's Watch stream at
  `/srv/watch-stream/`) except a live stream for the player and the cover (one
  frame), so previews, image previews, sprites, phashes and marker previews
  for PikPak files fail at once and download nothing, whatever a Scan or
  Generate has switched on. PikPak bills every byte it sends (~4 TB a
  month), and each seek costs a whole rclone read-ahead: a preview is 12
  seeks (~150-400 MB), a phash 25 (~300-800 MB). To allow them again, set
  `STASH_FFMPEG_GUARD_ALLOW=cover,preview,phash` in Stash's environment
  (`cover` alone is the default; empty refuses covers too). Every other run
  is passed to `/usr/bin/ffmpeg` unchanged. Refusals are logged to
  `/srv/stash/ffmpeg-guard.log`, and Stash logs them as generator errors.
  Previews made before 2026-12-09 stay; jav-scout's card hover has none for
  PikPak scenes added since.
- **A scan** reads only what fingerprinting and probing need, ~110 MB a file
  through rclone's read-ahead (44 files: 4.9 GB, 2 minutes, on 2026-11-27);
  unchanged files are skipped by later scans. MD5 must stay off
  (Settings > System > Calculate MD5): Stash hashes in-process, which reads
  the whole file, and the guard cannot stop that.
- **Ads** in the downloads are kept out by Stash's exclude patterns
  (`^/mnt/pikpak/.*/2048/`, the recurring ad file names, `.Trash-1000/`).
- **The job** reads the source over SMB like any other library; it is
  downloaded once into the NAS's rclone cache (50 GB, 72 h).
- **Archiving stays in the cloud.** With **Cloud archive** set to
  `/mnt/pikpak/Scraped = /mnt/pikpak/Archive`, a restored source folder
  moves to `/mnt/pikpak/Archive/<folder>` on PikPak instead of to the
  Archive root, by the same rules (every video in it restored, no job left,
  nothing overwritten). The moves are server-side `operations/movefile`
  calls on the mount's rclone RC (instant, nothing downloaded). Then the
  mount's listing is refreshed and the destination is scanned. Stash
  can't move a file on the read-only mount, but the scan finds the file it
  knows (same fingerprint, old path gone) and updates its path ("... moved
  to ... Updating path"), so the scene keeps its id, history and tags; the
  scan reads only the fingerprint's head and tail of each video. The
  destination must be inside a Stash library (`/mnt/pikpak/Archive` is
  one), or the scene would lose its file. The RC credentials are read from
  `~/.config/jasna-batch/rclone-rc.env` (`RCLONE_RC_USER`/`RCLONE_RC_PASS`,
  chmod 600), not from Stash's settings. Every call names the remote's root
  (`fs="pikpak:"`) plus a path: a `pikpak:<path>` Fs would be a second
  PikPak login, and its token refresh logs the mount out. Read-only folders
  that no Cloud archive entry covers stay where they are.

### Upgrades (a better copy replacing one in the library)

jav-scout's upgrade **Accept** links a PikPak copy's scene to the scene it
replaces with custom fields: `upgrade_of` (the replaced scene, one part of
it), `upgrade_stem` (`1`: the parts line up) and `upgrade_timed` (`1`: that
part's runtime matches within 3 s). For such a source the restoration:

- lands in a folder named after the **replaced** copy's folder, and with
  `upgrade_stem` its file is named after the replaced part
  (`MILD-951-pt1_LTX_jasna.mp4`), else after the new copy's own name;
- gets its sidecars from the replaced copy's folder: the NFO (edited as
  usual), art and folder-level files always; subtitles and WhisperJAV
  sidecars only with `upgrade_timed`, as they'd be out of sync otherwise;
- gets the replaced scene's Stash metadata on top (title with the marker,
  code, studio, performers, tags, cover...: empty fields filled, lists added to).

The new copy is still what Jasna restores and what is tagged Restored.
jav-scout's Accept has already moved the replaced copy to its trash
(`z_trash`, tagged `Upgrade: replaced`); jasna-batch moves nothing of it.
A scene without `upgrade_of` is handled exactly as before.

**Subtitles on another timeline (0.16.0).** When `upgrade_timed` is off, the
replaced copy's subtitles are not copied, because they would be out of sync.
Instead, once a Sync has ingested restorations, it queues the
[subtitle-sync](../subtitle-sync) plugin's **Carry subtitles to upgraded
copies** for their codes. That task matches the replaced copy's soundtrack
against the restoration's and writes the re-timed subtitles beside it. It
writes only files the restoration lacks, so subtitles copied at ingestion
stay, and a code with no replaced copy in the trash costs nothing. Tick
**Leave subtitles to me** to stop it.

## Install

1. Set up stash-jasna-bridge with `jasna.manage_process = true` and a
   `[batch]` section (`enabled = true`, optionally `output_roots`,
   `scratch_dir` on a local disk, `min_free_gb`). Restart it.
2. Install this plugin from the plugin source (Settings > Plugins >
   Sources) or symlink the folder into Stash's `plugins/` directory, and
   `pip install -r requirements.txt` into the Python Stash runs plugins
   with (Settings > System > Python path).
3. Settings > Plugins > Jasna Batch: set **Target root** (a folder under
   one of your Stash library paths, visible to the bridge host under the
   same path or via its `[[paths.map]]`) and **Presets**, e.g.

   ```
   LTX = --restoration-model-name ltx --codec hevc --cq 24 # standard LTX;
   LTX hq = --restoration-model-name ltx-8step --codec av1 --cq 30
   ```

   or build them with **Edit presets…** under the setting (see
   [Editing presets with a form](#editing-presets-with-a-form)).

   Leave **Bridge URL** empty for a bridge on the Stash host at its default
   port; this plugin runs on the server, so the browser's `/jasna` route
   does not apply. The scan of each new folder uses Stash's own scan
   defaults plus whatever **Generate on scan** names (default `sprites`,
   the scene scrubber, which a stock Stash leaves off during scans).
   **Audio codec** (default `aac`) makes the bridge re-encode any non-AAC
   audio after Jasna finishes: Jasna copies the source's audio stream, so
   an MP3 or AC3 source would otherwise become an MP4 Stash plays without
   sound. The command sidecar says what was done.
4. Run the **Check settings** task (Settings > Tasks). It asks the bridge
   whether it can run a job (binary, models, activation, scratch space,
   GPU), verifies the target root, the library path and that an NFO parser
   is hooked on scene creation, and creates the tags: `Jasna-Batch`
   (parent), `Jasna-Batch Queue: <preset>` per preset, the four status tags,
   `Jasna-Batch: Restored` and `Jasna-Batch: Output`.

Then tag a scene `Jasna-Batch Queue: LTX` from its page. The
[trigger-tag-gate](../trigger-tag-gate) plugin sees the tag and runs
**Queue tagged scenes**, the tag turns into `Jasna-Batch Status: Queued`, and the Stash log says which job it
became. Long jobs are normal (an LTX preset can take hours per film); the
bridge's `journalctl --user -u stash-jasna-bridge` and `/jasna/health`
show progress.

## Editing presets with a form

**Edit presets…**, under the Presets setting, opens a dialog that edits the
presets without typing command lines. On the left are the presets (+ New,
Duplicate, Delete). On the right are a preset's name, its comment and a
form of Jasna's options in Jasna's own groups (Restoration, Encoding,
Upscale whole video, Detection, ...), each with its default and Jasna's
help text. Find filters the options by name or help text. The options
come from the first bridge that answers `GET /options` (bridge 0.8.0 or
later), which reads `jasna --help` of its Jasna, so a new Jasna's options
appear without a plugin update. With several nodes on different Jasna
versions, the form shows that one node's options.

- Only what differs from Jasna's default is written: a field left at
  "default" adds no flag.
- **jasna-batch** at the top holds this plugin's own flags, which Jasna's
  help does not list: `--pre-upscale` (2x before restoring) and
  `--auto-lut`. A preset with the old bare `--upscale` loads with the
  switch on and is written as `--pre-upscale` once you change it. Jasna's own `--upscale <method>` is under *Upscale whole
  video*.
- **Encoding** starts with a **skin-tuned AV1 (NVENC)** switch. It writes
  only Jasna's own flags: `--codec av1 --cq 38 --encoder-settings
  preset=p7,multipass=fullres,tune=uhq`, which the fields below it then show. Other
  encoder settings stay. These are the settings picked in an NVENC test (see
  `stash-jasna-notes/av1-nvenc-encoding for skin texture.md`). Jasna's
  defaults already have temporal AQ, lookahead and B-frame references, and
  AV1 comes out 10-bit; the switch adds the slowest preset and a
  full-resolution second pass, which keep skin texture. Up to 0.29 it also
  wrote `aq-strength=5`, which did nothing: Jasna passes `lookahead_level 1`,
  and with it NVENC ignores spatial AQ. A blind A/B against real AQ
  (`lookahead_level=0`) showed no visible preference, so the switch no longer
  writes it, and turning the switch on or off removes a leftover
  `aq-strength=5` (any other value stays).
  Since 0.31 it also writes `tune=uhq`, NVENC's ultra-high-quality tuning
  (Jasna's bundled ffmpeg has it). On Jasna output it needed 4-10% fewer
  bits at CQ 38 (7% at equal VMAF over 8 clips), and a blind A/B could not
  tell it from the old settings on 6 of 6 clips; it encodes about 10%
  slower, which restoring hides. The same test kept CQ 38 and Jasna's
  `maxrate` cap: CQ 34 without the cap (40-55% more bits) was not visibly
  better. A preset saved before 0.31 still shows the switch on; the form
  flags it, and switching it off and on adds `tune=uhq`.
  Jasna takes no bitrate target, so CQ 38 stands in for the 2.5 Mbps pick
  (about 2.6 Mbps on a 1080p test file); lower `--cq` gives more detail and
  bigger files. It needs an RTX 40-series or newer card: on an older one
  Jasna switches to the CPU encoder, which refuses `preset=p7` and
  `multipass`. Switching it off removes the codec, the CQ and its three
  settings. While it is on, the codec stays `av1` (switch it off to pick
  another), and the form never offers the `cpu` encoder next to NVENC-only
  settings (`preset=p1`…`p7`, `multipass`, NVENC `tune` values), whoever typed them. Preset
  text written into the setting by hand is checked on Save: `cpu` with
  those settings is refused, and a leftover `--cq 38` on HEVC or H.264 is
  flagged.
- **Other flags** keeps, as typed, every flag the form does not show: the
  ones it leaves out (`--device`, `--log-level`, streaming, activation,
  Topaz and image-only options), a bare `--retarget-high-fps` (a choice
  in Jasna 0.13, which the bridge spells for each node), or anything this
  Jasna does not know, which is flagged.
- The flags the bridge sets or refuses (`--input`, `--output`,
  `--segments`, ...) are refused here too.
- The footer shows the setting text Save will write, and the problems
  that would make a task skip a preset (name, two presets with one output
  file name, no flags, `--lut` with `--auto-lut`). Save asks the plugin to
  read the text the way every task does, writes the setting, and reloads
  the page when the dialog closes.
- A preset you did not change is written back exactly as it was, so its
  queued jobs stay current. Queued jobs of a changed preset keep their old
  flags until **Refresh queued jobs**, which the dialog offers after
  saving.
- A renamed preset has a new trigger tag (*Check settings* creates it).

## Upscaling before Jasna

Add `--pre-upscale` to a custom preset to upscale the source 2x first:

```
LTX 2x = --pre-upscale --restoration-model-name ltx --codec hevc --cq 24
```

The flag is a plain switch (`-pre-upscale` works too). Until 0.18.0 it was a
bare `--upscale`; presets and queued jobs that still say that keep working.
The output is twice the source's size: 480p comes out 960p, 720p comes out
1440p. The method is set in the plugin
(`UPSCALE_METHOD` in `jasna_batch_core.py`, `METHODS` in
`jasna_batch_upscale.py`): `qtgmc-compact-2x`, QTGMC deshimmer and the
2xNomosUni Compact model from
upscale-toolkit. It runs on the job's GPU turn, so it counts towards the
job's time on the queue page. The upscaled file is near-lossless HEVC (QP 20)
on the bridge's local scratch, about 15-30 MB per minute of video (6 GB for
three hours of 720p), and is deleted with the job's working folder. The job
fails at the start if the scratch disk may not hold it, estimated
pessimistically from the frame count and output size.

Jasna 0.12.3 has an `--upscale` of its own, which takes a model and runs
after restore: `--upscale span --upscale-height 1080`. That is why this
plugin's switch is called `--pre-upscale`. An `--upscale` followed by a value
is Jasna's and goes to Jasna unchanged; a bare one is read as the old
spelling of `--pre-upscale`. A preset can use both.

- **Sources up to 720p.** The limit is the source's height, not the
  output's. A taller source is not queued: the scene goes to
  `Jasna-Batch Status: Failed` and loses its trigger tag.
- **Every frame goes where its time says.** The upscale writes a constant
  frame rate and Jasna takes the audio from the source, so since 0.7.0 the
  pipeline (`vs_pipeline.py --retime`, the toolkit's `retime.py`) reads each
  decoded frame's time from BestSource and puts the frame in its nearest
  slot, at the rate the frames step at:
  - a slot with no frame shows the frame before again: dropped frames,
    damaged frames and MPEG-4 "not coded" frames in `.avi`, which decode to
    nothing (BUR-144.avi);
  - a frame whose slot is taken moves one slot. Many `.wmv` files stamp
    some frames a slot late, in steps of 0, 33, 100, 100 ms at 30 fps
    (ARKJ-009.wmv); every frame is kept;
  - a frame that would land more than one slot late is dropped. This only
    happens in a section at a higher rate than the file's usual one, such as
    60 fps parts in a 30 fps file;
  - 24 fps sections in a 29.97 fps file get the frame repeats an NTSC DVD
    has.

  The job log says how many frames were repeated, moved and dropped. The
  rate is read from the frame times: the mean step over 30-frame runs
  without a gap, snapped to the container's rate or a standard one when
  within 0.2%, the closest of those (30 and 29.97 are 0.1% apart). Files
  BestSource has no frame times for (packed B-frames in `.avi`) are taken in
  order at the container's rate, checked against the packet count.
- **Broken files fail in seconds, not after the run.** A gap of more than
  30 s with no frame, which would repeat one frame for minutes, or a clock
  that jumps back more than 1 s, stops the job right after BestSource reads
  the file and before any upscaling. A file without frame times whose frame
  count would end more than 0.5 s from its packet count stops there too. The
  check of the finished file stays as a backstop.
- **Bridge setup.** On each node that should upscale, install upscale-toolkit
  (in `~/Applications/upscale-toolkit`, or set `JASNA_UPSCALE_TOOLKIT` for the
  bridge's service) and point `batch.wrapper` at this plugin's
  `jasna_batch_upscale.py`. Nodes without a wrapper are skipped for these
  presets, and *Check settings* reports whether the wrapper can run.

## Audio an MP4 cannot hold

Jasna copies the source's audio into its MP4 output, so a source with audio
an MP4 cannot hold, such as WMA Pro in a `.wmv`, fails at the end of the job,
when Jasna first writes the output. The same wrapper fixes this for every
preset. Before Jasna starts, it asks ffmpeg whether each audio stream fits in
an MP4. If one doesn't, it remuxes the source into the job's working folder,
copying the video and converting that stream to AAC. A 2-hour WMV takes about
1.5 minutes. Other sources go to Jasna as they are. Upscale presets do the
conversion in their own mux step.

This only happens on nodes whose `batch.wrapper` points at
`jasna_batch_upscale.py`; on other nodes these sources still fail.

## Options a newer Jasna renamed

A queued job keeps the flags its preset had when it was queued, so a job
queued before a Jasna upgrade can carry an option the new Jasna rejects.
DV-1400 failed this way on 2026-11-20 with `--experimental-ltx-less-overlap`,
which 0.12.2 replaced with `--ltx-overlap`. Before any other step, the
wrapper reads the installed Jasna's `--help` (about 2 seconds):

- an option listed in `RENAMED_FLAGS` in `jasna_batch_core.py` is rewritten
  (`--experimental-ltx-less-overlap` becomes `--ltx-overlap 17`), and the
  job log says so;
- any other option that Jasna does not take fails the job at once, before
  an upscale or audio conversion has spent time on it.

Add a line to `RENAMED_FLAGS` when a Jasna release renames an option.
Then fix the presets and run *Refresh queued jobs*.

## Per-video colour LUT

Many older titles have a yellow or warm cast, and milky (lifted) blacks.
Add `--auto-lut` to a preset to give each source its own correction LUT:

```
LTX auto = --auto-lut --restoration-model-name ltx --codec hevc --cq 24
```

Before Jasna starts, the wrapper runs `jasna_batch_lut.py` on the source.
It samples 80 frames, which takes 15-40 seconds, and measures three things:

- **warmth**: how much redder than blue the brightest surfaces are (walls,
  sheets, clothing),
- **skin**: how red the skin already is, and
- **black floor**: how dark the darkest parts get, as video luma (16 is true
  black).

**White balance** (0.23). From warmth 0.12, 55% of the measured cast is taken
out: per-channel gains in linear light that move the bright near-neutrals
toward grey, with each pixel's brightness kept. MIGD-358 is a fixed look, not
a white balance (it moves greys toward magenta and blue), so on its own a
strong yellow cast came out redder (CPM-06). In a blind test on 23 videos
(2026-12-13, three versions each) a white balance won 17. Cancelling about
55% fitted the verdicts best, whatever the skin; full neutral looked too
cold. It runs whether or not MIGD-358 does, so warm videos with already-red
skin, which get no MIGD-358, are now cooled too.

**Colour.** Bombadil MIGD-358 is blended with no change at all. A cast
below warmth 0.12 gets no colour change; from there the blend rises to the
full LUT at 0.18. MIGD-358 also adds red to skin, so the blend drops to
nothing when skin is already red (0.28 full, 0.30 none). These cut-offs
were judged by eye on 25 videos and checked blind on 18 more.

**Blacks.** A black floor of 29 or more is taken down to 18, whites kept,
with a soft toe so shadow detail is compressed rather than clipped. Below 29
blacks are left alone: in a blind test the fix won 9 of 9 videos at 30 and
above but looked artificial on most at 24-29, mainly modern releases. MIGD-358
itself moves blacks only 1-4 levels.

**Subtler by default** (0.29). The rule above was fitted to the 48 LUTs set
by hand in jav-scout's Jasna tab on 2026-12-13/14, which were consistently
gentler: the white balance takes 35% of the cast out (was 55%), MIGD-358
peaks at 0.75 (was 1), and the black fix takes 80% of the lift out: it
corrects from 18 + 0.8 x (floor - 18), so a floor of 40 is treated as 35.6
and lands near 21 rather than 18. It still starts at a floor of 29. A
measured `.lut.json` is worked out again from its stored numbers under the
current rule at every job and preview, so no video is read again; manual
ones are used as they stand.

**Skin hue** (0.27, manual only). Some old titles read "green" although their
greys are neutral: the skin is yellow (hue 25-28 degrees, where most sit near
20). A manual record's `"skin_hue"` turns skin-like hues that many degrees
toward red (negative: toward yellow; at most 15 either way), after MIGD-358.
Only hues from 0 to 55 degrees at moderate saturation move, about the grey
axis with brightness kept, so greys, whites and strong colours stay put; wood
and beige walls move a little with the skin. In a blind test on CPM-06 and
DLD-013 (2026-12-13, 12 frames, 0/3/6/10 degrees) a turn won 8 of 12: 3
degrees most often, 6 sometimes, 10 never. Evenly removing green instead
turned the walls pink first. The measurement never sets it: two videos are
too few for a rule.

All go into one LUT (white balance, then the black curve, then MIGD-358, then the skin hue). A source that needs neither goes
to Jasna without one.
Otherwise the flag becomes Jasna's `--lut`, which Jasna applies on the GPU to
the restored frames before encoding.

Two files go next to the source:

| File | What |
|---|---|
| `<stem>.lut.json` | what was measured, the blend, the black fix, the cut-offs (always) |
| `<stem>.lut.cube` | the LUT Jasna got (only when there is a colour or black correction) |

They are sidecars, so ingest copies them next to the restored file under its
new name (`CODE_LTX-auto_jasna.lut.json`), and the record stays with both
files.

- **Reviewing and overriding.** An existing `.lut.json` is used as it is, and
  the source is not measured again, unless it was written before 0.19
  (it has no black floor). A record from before 0.23 has no `"wb"`: it gets
  the white balance rule from its warmth, without measuring again. To change one video, set `"manual": true`, a
  `"blend"` of your own (0 = no colour change, 1 = full MIGD-358), a `"wb"`
  (0 = no white balance, 1 = whites fully neutral; a manual record without
  one gets none), `"black_fix"` (true or false; it corrects from `"black_floor"`)
  and, if you like, `"skin_hue"` (degrees, + = skin toward red) in its
  `.lut.json`, then queue it again. Delete the `.lut.json` to have it
  measured again. To look before anything runs,
  measure ahead on the bridge host:
  `~/Applications/upscale-toolkit/.venv/bin/python jasna_batch_lut.py VIDEO...`
  (any Python with numpy works).
- **Read-only source folders.** The LUT is written to the job's working
  folder and is used but not kept. The job log says so.
- **Not with `--lut`.** A preset with both is refused by *Check settings* and
  by the wrapper.
- **Bridge setup.** This uses the same `batch.wrapper` as `--pre-upscale`. It
  also needs a Python with numpy: the wrapper uses `JASNA_LUT_PYTHON` if set,
  else its own Python if that has numpy, else upscale-toolkit's venv. It
  needs the base LUT at
  `~/Applications/JasnaCubemaps/Bombadil_LUTs/Bombadil MIGD-358.cube` (or
  `JASNA_LUT_BASE`), and a Jasna that has `--lut` (0.12.x does). Nodes
  without a wrapper are skipped for these presets.
- **Can be combined with `--pre-upscale`.** The LUT is measured on the original
  source first, so an unreadable source fails within a minute instead of
  after the upscale.

## Previewing a preset's colours

The `preview` mode (no task: jav-scout's Jasna tab runs it through Stash's
`runPluginOperation` with `mode: preview`, `scene_id`, `preset` and
`allow_pikpak`) answers before/after frames of what a preset will do to a
scene's colours. It changes nothing a job would do differently:

- **The job's LUT.** For an `--auto-lut` preset it runs `jasna_batch_lut.run()`
  on the file a job restores (the scene's primary file). That reuses the
  `.lut.json` beside it, or measures and writes one, so the job later reads the
  measurement the preview showed (the bridge copies the sidecars along with a
  PikPak source). When there is no sidecar but the color-cast plugin has a
  current result for that file (same method tag and oshash), that result is
  written as the sidecar, with today's cut-offs, instead of measuring again.
  A fixed `--lut` file is used as it is. A preset with neither changes no
  colours.
- **`--sharpen`** is applied too, with ffmpeg's `cas` (Jasna's help says its
  sharpen matches that filter).
- **Six frames from the source itself**, spread over 10–90 % of it, at full
  resolution. Each is decoded once to a lossless RGB frame, and the colour
  steps are applied to that frame, so there is one seek per frame.

Not shown: the restoration, an upscale (`--pre-upscale` changes size, not
colour) and deinterlacing.

A PikPak file isn't read until the caller says yes: the first answer is
`{"confirm": {"seeks", "low", "high", "measure"}}`, the download quota it would
use (6 seeks, plus 80 for the measurement when the file has none; 15–35 MB a
seek). A job measures its NAS copy of a PikPak file without using quota, so a
measurement made by a preview is extra.

**PikPak files fetched to the NAS** (0.28.0, stash-jasna-bridge 0.9.0). The
PikPak mount is read-only, so a preview's measurement or a saved LUT can't sit
beside a PikPak file. The `fetch` mode (`scene_id`) asks the bridge node that
stages cloud sources (the one whose `/batch` has `staging`) to copy the scene's
PikPak file to the NAS now (`POST /fetches`); `fetch_state` answers every copy
it has or is making (`GET /fetches`: `stash_source`, `state` queued, held,
copying, ready or error, `bytes`, `total`, `path`). Once a copy is ready,
`preview`, `lut_save` and `lut_reset` work on it instead of on PikPak: frames
and the measurement cost no quota, the `.lut.json`/`.lut.cube` are written
beside the copy, and the job queued later reads that same copy with them (the
bridge claims it instead of copying again). `lut_save` on a PikPak file without
a ready copy is an error that says to fetch it first; `preview` without one
still reads PikPak after the confirm above, and its answer carries `fetch`, the
copy under way if any. The plugin reads the copy at the path the bridge
reports, so the staging folder must have the same path on both hosts.

**The live presets** (0.21.1). The `check_presets` mode without a `presets`
argument answers the live setting as every task reads it (skipped presets in
`problems`), and for each preset its trigger tag, `upscale`, `auto_lut`, a
fixed `lut`, and the bridge `nodes` that take it (none is a problem too), plus
`upscale_max_height`. jav-scout's Jasna tab lists presets from this, so it
follows any change to the setting without parsing flags itself. With a
`presets` draft it checks that draft, as the preset builder always has.

**Adjusting** (0.22.0). `preview` takes an `adjust` argument (JSON
`{"blend", "wb", "black_fix", "black_floor", "skin_hue"}`, blend 0–1.5, wb 0–1 since 0.23,
skin_hue ±15 degrees since 0.27) for an `--auto-lut`
preset: the frames are rendered with a cube built from those values by the
job's own `build_lut`, and the sidecar is left alone. The answer's `colour`
block carries what the caller needs to redraw live: the measured values, the
automatic and applied ones (`source` auto, manual or adjusted), the cut-offs,
and the base LUT's cube data; each frame has `stats` (warmth, darkest 1 % as
TV luma, mean luma, skin R/G, skin hue in degrees since 0.27) before and after;
`colour.skin_hue_max` says the skin hue step is there.

`lut_save` (`scene_id`, `adjust`) writes those values to the scene's
`.lut.json` as a manual record (`manual: true`, the measurement kept under
`auto`, `manual_date`/`manual_by`) and rebuilds the `.lut.cube`; jobs use a
manual record as it is. `lut_reset` (`scene_id`) puts the measured values
back. Both work on the sidecar a preview wrote (none yet is an error) and
read no video, so neither uses PikPak quota.

**Calibration** (0.24.0). The preview reproduces Jasna's colour path as
measured against Jasna 0.13.0 itself on 2026-12-13. Jasna was run with only
`--lut`/`--sharpen` (`--restoration-model-name none`, lossless `--codec ffv1`)
on four 2-second clips: 720p and 1080p H.264 tagged BT.709, and 406p and 480p
MPEG-4 with no tags. Its output was compared frame by frame with ffmpeg's
version of the same steps:

- **Which matrix Jasna works in** (0.26.0) depends on its version. Jasna
  0.13.1 reads a source with its tag (untagged: BT.601 at 576 lines or
  less, BT.709 above, as mpv does), applies the LUT there and writes the
  output with the same matrix and tag. The preview grades the very picture
  players show as "before", so with no colour step the two are the same.
  Jasna 0.13.0 read every source as BT.709 and tagged its output BT.709;
  stash-jasna-bridge re-tags such outputs BT.601 (0.6.1 untagged SD, 0.8.2
  any BT.601 source), and the preview modelled that round trip (0.25.0).
  `CALIBRATION["jasna_matrix"]` picks the rule: `"source"` for 0.13.1,
  `"bt709"` for 0.13.0. jav-scout's live view follows whichever the
  preview reports.
- **The LUT**: trilinear interpolation on a 16-bit intermediate.
  Tetrahedral is within 0.01 level, and the order of LUT and sharpen makes
  no difference.
- **`--sharpen`** matches ffmpeg's `cas` at about 0.64 (for Jasna's 0.1) to
  0.67 (for its 0.5) on fine-detail energy, so `cas` gets 0.635 + 0.075 × the
  preset's value. At the same number `cas` is much weaker.

The result is within 0.4–1.0 level on average (99th percentile ≤ 4 levels) of
Jasna 0.13.0's output on all four clips; the old settings were 2.2–3.1 off on
the SD ones. **Jasna 0.13.1** (checked the same day) gives identical output on
BT.709 sources and works BT.601 sources in BT.601; with the `"source"` rule
the preview is within 0.6–0.95 level of it on all four clips, LUT and sharpen
included. (0.24.0–0.25.0 said 0.13.1 came out cooler on SD with a LUT: that
was its BT.601-tagged output decoded as BT.709, not a difference in Jasna.)
The settings are `CALIBRATION` in `jasna_batch_preview.py`; measure
again after a Jasna update that touches colour.

## Archiving restored sources

Tags keep restored sources out of the next pick, but you may also want them
out of the way on disk. Set **Archive root** to a folder under a Stash
library path, say `/storage/pool/.pr0n/Sorted/Archived`, and the source
scene's whole folder (video, NFO, subtitles, artwork, `extrafanart/`, ...)
moves there:

```
{archiveRoot}/{library folder name}/{path inside the library}
```

```
/lib/Censored/Censored HD/MIGD-100 Rio Hamasaki - Title (2008-02-01)/
  -> /lib/Archived/Censored/Censored HD/MIGD-100 Rio Hamasaki - Title (2008-02-01)/
```

The library's name is kept, so folders from two libraries cannot collide,
and the old place can be read from the new one.

Folders move at two times:

- **Archive after restore** on: Sync moves the folder as soon as the
  restoration has been ingested.
- **Archive restored sources** task: moves every source scene carrying a
  Restored tag at once, whenever you run it. Run its dry run first.
  Use this to archive what was restored before you set the option, or with
  the option off if you would rather tidy up now and then.

A folder moves only when:

- **every video in it is restored.** In a multi-part folder where one part
  is still to do, the folder waits and the log names the part. A video that
  is not a Stash scene keeps the folder where it is too;
- **no job for a file in it is queued or running** on any node, since moving
  the file would break that job. If a node cannot be asked, nothing moves
  that run;
- it is a scene's own folder, not a library's top folder (a video sitting
  directly in a library path is left where it is), and not already under the
  archive root or the target root;
- **nothing in the destination has the same name.** A clash stops that folder
  and the log names the files. Nothing is overwritten.

**Scenes keep their ids.** Each video moves through Stash's `moveFiles`, so
the scene keeps its id, tags, play history and markers. The plugin checks
on disk that each file arrived. The other files are then moved after it and
the emptied folder is removed. If a step fails, what has moved stays in the
archive and the rest stays put; run the task again to finish.

- Artwork Stash knows as images (in a library that includes images) is
  moved as a file, so Stash's image records point at the old path until
  the next **Clean**, or until a scan of an archive library that includes
  images finds them by fingerprint.
- *Check settings* verifies that the archive root is writable, that a
  library path covers it, and that it is not inside the target root or the
  other way round.
- Queueing an archived scene again works; its output still goes to the
  target root, named after the folder.

## Several bridges (one per GPU host)

List them in **Bridge URL** as `name = url` entries separated by `;`, with
what each node is worth and what it may run:

```
debeast = http://127.0.0.1:8770/jasna speed=3; rtx3060 = http://192.168.11.157:8770/jasna only=LTX
```

Each node is a stash-jasna-bridge with `[batch]` enabled on its own GPU
host. A tagged scene goes to the node with the least waiting time: the
seconds of source video queued and still running there (Stash knows the
durations; the running job counts by the percent the bridge reports),
divided by the node's `speed` (relative throughput, default 1; a 4090
against a 3060 is about 3). `only=A, B` keeps a node to those presets
(say, a card without the VRAM for an LTX model). An unreachable node, or
one whose batch queue is off, is skipped with the reason in the log; a
scene already queued or running for that preset on any node is not queued
again. *Sync jobs* walks every node (each bridge's callback runs it; a
node that is down is reported and skipped), the command sidecar names the
node, and *Check settings* checks each node and says which presets it
takes. Every node needs the media and the target root at the same paths
(or its own `[[paths.map]]`), a `stash.url` that reaches this Stash for
the callback and scene lookups, and the plugin's Bridge token if it uses
`auth.mode = token`. The jasna-switch plugin takes the same list (with the
browser-side addresses) so the live toggle can use the second GPU too.

## Watching the queue

The bridge serves the queue as a page for a phone or desktop browser at
`<bridge>/queue` (with the usual reverse-proxied bridge:
`https://<your stash>/jasna/queue`): the running job with its elapsed
time, the queued jobs in order with a Remove button, and the last finished
ones with duration, size, error and a link to Jasna's log. Scenes are named
with their Stash titles and link to the scene. The link is shown under the
**Queue page** setting on Settings > Plugins: one page showing every node
(each with its GPU meter, running and queued jobs, and **Pause** / **Pause
now** / **Resume** buttons) plus one link per node. Set that setting only
when a bridge is on another origin (`name = url; ...` for several).

**Pause** lets the running job finish and starts no other on that node;
**Pause now** also stops the running job and puts it back at the head of
the queue (Jasna cannot resume a run, so its progress is lost), which frees
the GPU for other work within seconds. A paused node gets no new jobs from
this plugin (they go to another node, or wait on the least loaded one when
every node is paused) until **Resume**. The pause survives a bridge restart.

## Tasks

- **Check settings** - everything above, writes only tags.
- **Queue tagged scenes** - submit every scene carrying a trigger tag
  (scenes tagged while the bridge was down). trigger-tag-gate runs it
  whenever a trigger tag is added.
- **Sync jobs** - match status tags to the bridge's jobs and ingest the
  finished ones. The bridge runs this itself after every job state change
  (`batch.notify_plugin` / `notify_task` in `bridge.toml`); run it by hand
  to retry an ingestion after fixing its cause (a failed ingestion leaves
  the job unacknowledged on the bridge and the scene `Jasna-Batch Status: Failed`).
- **Refresh queued jobs** - a job keeps the flags its preset had when it
  was queued. This requeues every queued job whose flags differ from its
  preset's current ones (after a preset edit, or a Jasna upgrade that
  renamed an option) with the current flags, in the same place in its
  node's queue: the bridge cannot edit a job, so it cancels the job,
  submits it again and moves the new one back. Check settings lists these
  jobs as a problem.
- **Tag restored sources** - walk the target root and add the Restored tag
  for its preset to the source scene of every `{stem}_{preset}_jasna.mp4`
  found there, and the Output tag to that file's own scene, also for
  restorations made before this plugin or by hand. The source is the
  scene outside the target root whose file has that stem; a stem that
  matches no scene or several is logged and left alone. Run it once after
  installing, and again after restoring something outside the plugin.
- **Tag Jasna versions** - walk the target root and add `Jasna <version>`
  to the scene of every restored file, reading the version from the
  `-jasna-command.txt` sidecar beside it. Sync tags new restorations
  itself; run this once to backfill the ones made before 0.15.0.
- **Archive restored sources** - move the folder of every restored source
  to the Archive root (see above).
- Queue, sync, refresh, tag restored sources, tag Jasna versions and archive each have a **dry run** variant.

Sync marks a failed job's scene done, not failed, when the job's output
file already exists: another job for the same scene and preset made it,
for example a retry from the queue page of a job that had been redone.

**Stop after** = `prepare` halts the chain after the folder is prepared,
without scanning, to check the files by hand first.

## Requirements

- stash-jasna-bridge with the batch queue (0.4.0+ for pausing), Jasna 0.11.x with the
  models your presets use already downloaded (Jasna's download prompt is
  interactive; a headless job would stop there), and the per-machine
  activation done.
- Stash v0.31.x; `stashapp-tools` in Stash's plugin Python.
- The [trigger-tag-gate](../trigger-tag-gate) plugin, enabled (since 0.12.0).
  It replaces this plugin's own scene-update hook, which started Python on
  every scene of every bulk edit. Without it, tagged scenes wait until
  **Queue tagged scenes** is run by hand.
- An NFO parser hooked on scene creation, i.e. nfoSceneParser with its
  `Scene.Create.Post` hook enabled, for the NFO -> Stash step.

## Notes

- Nothing is deleted or overwritten: the source stays (it only moves, whole,
  when an Archive root is set), an existing output
  is never replaced (the bridge fails the job and keeps its result in its
  scratch folder), and sidecars are copied only when missing or of a
  different size.
- Tests for the naming, sidecar and NFO logic need no Stash:
  `python3 -m unittest discover -s tests -v` from this folder.
