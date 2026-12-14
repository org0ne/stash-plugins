# censored-archiver

Once a restored version of a censored scene exists (an LTX or Jasna DL
library, say), the censored original is clutter. This plugin finds every
censored scene whose **studio code** is also the code of a scene in one of
the **reference** libraries and moves its whole scene folder into an
**archive** folder that mirrors the original tree:

```
Censored/Censored HD/ABP-984 Actress - Title (2020-06-12)/
  -> Archived/Censored/Censored HD/ABP-984 Actress - Title (2020-06-12)/
```

Videos move through Stash's own `moveFiles`, so each scene keeps its id,
metadata, play history, markers and captions, and no scan is needed. The
rest of the folder (`.nfo`, artwork, subtitles, `extrafanart/`, ...)
follows by rename once the videos have arrived. Nothing is overwritten and
nothing is deleted.

It complements [jasna-batch](../jasna-batch)'s *Archive restored sources*
task, which only knows the scenes it restored itself (by their Restored
tag). This one matches by code, so it also catches restorations made
elsewhere.

## Install

1. Install from the plugin source (Settings → Plugins → Sources), or symlink
   this folder into your Stash `plugins/` directory and reload plugins.
2. Install the Python packages into the interpreter Stash runs plugins
   with (Settings → System → Python path):

   ```
   /path/to/stash/.venv/bin/pip install -r requirements.txt
   ```

3. Fill in the settings (Settings → Plugins → Censored Archiver) and run
   **Check settings**.

## Settings

| Setting | Meaning |
| --- | --- |
| Censored roots | Comma-separated folders holding the censored scenes, e.g. `/lib/Sorted/Censored, /lib/Sorted/Web Censored`. |
| Reference roots | Comma-separated folders holding the restored versions, e.g. `/lib/Sorted/LTX, /lib/Sorted/Jasna DL`. |
| Archive root | Where folders go: `{archive root}/{censored root's folder name}/{path inside it}`. Must be inside a Stash library path. |
| Undo log | JSONL file every moved folder is appended to. Blank = `.censored-archiver.jsonl` in the archive root. |
| Clean afterwards | Queue a Clean of the old folders after a run that moved something (see below). |

Paths are as the Stash host sees them. Roots of different kinds may not be
inside one another.

## Tasks

| Task | What it does |
| --- | --- |
| Check settings | Logs each root, whether it exists, how many scenes it holds and which library covers it; checks the archive root is writable and inside a library. Moves nothing. |
| Archive ... (dry run) | Logs every folder that would move, with its code, the reference library it matched and how many files go with it. Lists every problem, not just the first. |
| Archive ... | Moves the folders. Stops at the first error. |

## Trash mode (for jav-scout)

jav-scout's upgrade **Accept** moves a replaced copy out of the way with this
plugin, through Stash's `runPluginOperation` (there is no task button for it):

```json
{"mode": "trash", "scene_ids": "3058,3059", "trash_root": "/storage/pool/.pr0n/Sorted/z_trash", "dry_run": false}
```

Each named scene's folder moves whole to the trash root, mirrored by the root
it is under, the same way as an archive move: videos through moveFiles,
everything else by rename, an undo-log line per folder, nothing overwritten.
Since 0.7.0 a scene may be under any of:

- a censored root: `Censored/Censored VGA/X/` lands at `z_trash/Censored/Censored VGA/X/`;
- that root's mirror in the archive (an archived copy being upgraded):
  `Archived/Censored/Censored SD/X/` lands at `z_trash/Censored/Censored SD/X/`;
- a reference root (jav-scout trashes the LTX copy too when it upgrades an
  archived movie, so the archiver leaves the new censored copy alone until
  Jasna makes a new LTX one): `LTX/X/` lands at `z_trash/LTX/X/`. A
  reference copy's own folder sits right in its root.

Only Censored roots must be set; the archive and reference roots count when set. Unlike the archive, a
folder that can't move whole (another scene's video in it, say) fails the run,
so jav-scout knows. The trash root must be inside a Stash library.

## How a scene is picked

- Codes compare trimmed and case-folded, otherwise exactly (`abp-984 ` =
  `ABP-984`; `ABP984` does not match `ABP-984`).
- A scene is a candidate when it has a code, a file under a censored root,
  and some scene with a file under a reference root has the same code. Only
  the scene's files under a censored root move; its other files stay put.

## How a folder moves

For each candidate's folder, in order:

1. **Skipped** (logged, the run goes on) when the folder is less than two
   levels below its censored root (`Censored/Censored HD/` itself holds
   other scenes), or when it holds a video that is not a candidate: a part
   with another code, or a file Stash does not know.
2. **Stops the run** when a video Stash lists is not on disk, or when any
   file's place in the archive is already taken.
3. Every video goes through `moveFiles`, and each one is checked: gone from
   the old place, present in the new one.
4. Every other file follows by rename. Subfolders keep their layout. The
   emptied folder is removed.
5. Stash is asked again for each scene. Its file has to show the archive
   path.

Candidates in a subfolder of another candidate's folder move with the outer
folder.

Afterwards, old folder records and any images Stash had indexed in the old
folder (fanart, `.actors/`, when the censored library includes images) stay
in the database until the next **Clean**. Turn on *Clean afterwards* to have
the run queue that Clean for the old folders itself.

## Undoing a move

Each line of the undo log is one folder:

```json
{"time": "...", "source_folder": "...", "destination_folder": "...",
 "scenes": ["123"], "codes": ["ABP-984"], "matched": ["Jasna DL"],
 "files": [{"scene_id": "123", "file_id": "456", "source": "...", "destination": "..."}],
 "sidecars": [["<old path>", "<new path>"], ...]}
```

To put a folder back, call `moveFiles(input: {ids: [<file_id>],
destination_folder: "<dirname of source>"})` for each entry in `files`,
then move each `sidecars` pair back. A line with an `"error"` key is a
folder that stopped part way. It lists only what had moved by then.

## Join mode (for jav-scout)

jav-scout's **Multi-part** page joins a movie's parts into one file with this
plugin, through `runPluginOperation`:

```json
{"mode": "join", "folder": "/storage/pool/.pr0n/Sorted/Censored/Censored SD/BID-037 ...",
 "parts": ["BID-037-pt1.wmv", "BID-037-pt2.wmv"], "name": "BID-037",
 "target": "/storage/pool/.pr0n/Sorted/Censored/Censored SD/BID-037 ...",
 "trash_root": "/storage/pool/.pr0n/Sorted/z_trash", "copies": false, "dry_run": false}
```

- **No re-encoding** unless asked. ffmpeg copies the streams (`join_core.py`);
  parts that differ in codec, size, frame rate, audio, or (except H.264/HEVC)
  encoder setup data are refused before anything changes. That last one
  matters for old WMV2/VC-1: each part carries its encoder settings in a small
  header, a copy join keeps only part 1's, and part 2 then decodes into
  coloured blocks and smears (MUM-035).
- **`"reencode": true`** joins such parts anyway: each part is decoded with
  its own settings and the whole is encoded once as H.264 (libx264 `slow`,
  CRF 18) + AAC 192k in MP4 at part 1's picture size, aspect and frame rate
  (a part that differs is scaled and retimed to it; the first audio track
  only). About 9× real time on the Stash host. The check below skips the
  size rule for it. Parts with no video, no runtime, or audio in only some
  are still refused. MP4 parts with MP4 codecs
  stay MP4 (`+faststart`); WMV, AVI and the rest become MKV (AVI's DivX gets
  `mpeg4_unpack_bframes`; H.264 parts encoded separately, MKV with the
  parameter sets in-band).
- **Checked first.** The file is written as `.<name>.joining` and renamed only
  when its runtime matches the parts' (within 2 s or 0.2%), its video and
  audio tracks are there, it's at least 90% of their size and six seconds
  around each join decode. A retry reuses a joined file that checks out.
- **Subtitles.** Each set (`.en.srt`, `.ja.whisperjav.srt`, `.vtt`, `.ass`...)
  is merged into `<name><suffix>`, every part's cues moved by the runtimes
  before it; a part without the set still moves the ones after. Part 1's NFO
  becomes `<name>.nfo`.
- **The parts.** Each part's own files (video, subtitles, NFO, transcripts,
  hidden markers: names starting with the part's file name) go to the trash
  root like the trash mode, videos through moveFiles so their scenes follow,
  with an undo-log line (`"mode": "join"`). With `copies` (PikPak parts staged
  outside Stash's libraries) they are deleted instead. When `target` is
  another folder (a Censored HD/SD/VGA folder by the picture's height), the
  files the parts share (art, `extrafanart/`) move there too; a target that
  already holds videos is refused.
- The result comes back as JSON: the output path, container, size, runtime,
  the subtitle files written, and how many part files were trashed or deleted.

## Place and unstage modes (for jav-scout)

An upgrade accepted in jav-scout with "join the parts" is joined from copies
in a staging folder (`<staging root>/joins/<ID>/`) into its `joined/`
subfolder: join mode allows that target outside the censored roots only for
copies, inside their own folder. javinizer then organizes the joined file in
the staging folder, and `place` moves that one-video folder (`source`) to
`target` under a censored root, with the joined subtitles
(`<extras_name>.<lang>.srt` in `extras_folder`) renamed after the video.
Nothing is overwritten: a target that exists and isn't empty is refused.
`unstage` deletes the staging folder. Both only touch folders inside one of
jav-scout's staging folders (`joins`, `filehosts`, `usenet` under its staging
root since jav-scout 0.51; `_join` before) and outside every Stash library
and the trash, and `unstage` only a folder directly in one. Moves get an
undo log line (mode `place`).

## Tests

```
python3 -m unittest discover -s tests
```
