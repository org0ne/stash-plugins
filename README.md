# stash-plugins

A [stash](https://github.com/stashapp/stash) plugin source — install any
plugin below directly from **Settings → Plugins → Sources**, or clone the
one you want and symlink it into your `plugins/` folder for development.

## Install as a source

Add this URL under Settings → Plugins → Sources:

```
https://org0ne.github.io/stash-plugins/stable/index.yml
```

Stash will list every plugin in this repo, ready to install with one click.

## Plugins

| Plugin | Description |
| --- | --- |
| [av1-compress](plugins/av1-compress) | Re-encodes scenes to AV1 on an Intel Arc via [av1-worker](https://github.com/org0ne/av1-worker) at a target VMAF (default 97.5, adjustable), replacing a file in place only when the result is clearly smaller; originals wait in a trash root until a manual purge and can be restored by tag. Queue by tag, by task (highest bitrate first) or, behind a switch, every new scene. |
| [censored-archiver](plugins/censored-archiver) | Moves every censored scene that also exists in a reference library (restored versions such as LTX or Jasna DL, matched by studio code) into an archive folder that mirrors the original tree, sidecars included. Videos go through Stash's `moveFiles`, so scenes keep their id and metadata and no scan is needed; nothing is overwritten or deleted, and every move is written to an undo log. |
| [collection-colors](plugins/collection-colors) | Adds an identifying "Pill" to the scene cards and scene details. Uses the parent Library folder, which is auto-discovered — no hardcoded paths. Useful if you have Censored, Uncensored, Decensored, etc parent folders in your JAV Library |
| [color-cast](plugins/color-cast) | Measures each scene with jasna-batch's auto-LUT estimator (warmth of the brightest pixels, skin redness) and tags those the MIGD-358 LUT would correct `Color: warm cast` (and `Color: orange skin` for warm ones whose skin is already red), ready for a jasna-batch preset with `--auto-lut`. Runs per library from its settings page; never reads PikPak. |
| [copy-buttons](plugins/copy-buttons) | Click-to-copy buttons for performer names, performer disambiguations, and studio codes. |
| [jasna-batch](plugins/jasna-batch) | Tag a scene `Jasna: <preset>` to queue its file for an offline Jasna restoration on [stash-jasna-bridge](https://github.com/org0ne/stash-jasna-bridge). When the job is done the source folder's sidecars, subtitles and artwork are copied beside the restored file under its new name, the `.nfo` gets a title marker and extra genres, and the new folder is scanned so nfoSceneParser fills the new scene on creation. Status tags on the original scene follow the job. |
| [jasna-switch](plugins/jasna-switch) | Adds a JASNA ON/OFF toggle to the scene player that swaps playback to a live [Jasna](https://github.com/Kruk2/jasna) restored HLS stream and back, preserving position. Stash stays stock; Jasna can run on another host. |
| [jav-nfo-refresh](plugins/jav-nfo-refresh) | Refreshes Japanese-source metadata for tagged scenes from javstash.org, libredmm.com and jav321.com: original title/description into custom fields, optional English translation, scraped genres as tags, and the same data mirrored into the .nfo sidecar next to the video file. |
| [jav-layout](plugins/jav-layout) | Full Stash layout modification based on Dracula color scheme.  Cards, buttons, layouts, etc are all touched and massaged into a more coherent layout.  Additional nicities for JAV collectors include promoting performer names, studio codes and original titles to a more visible and prominent location whenever possible. |
| [subtitle-sync](plugins/subtitle-sync) | Carries the subtitles of a replaced copy (jav-scout upgrades) onto the new copy by matching the two soundtracks, so offsets, cuts, extra footage and drift are followed cue by cue; multi-part copies are merged and split by their parts, and nothing is written over an existing file. Copies on a read-only rclone mount are read in sparse windows and written through the rclone RC. Also re-times scenes tagged `Subtitles: resync` with [alass](https://github.com/kaegi/alass). |
| [subtitle_tagger](plugins/subtitle_tagger) | Tags scenes with the Whisper models used to transcribe and translate them (`Transcription: <model>`, `Subtitled: <model>`), read from the `*-whisper-command.txt` sidecar WhisperJAV writes next to each video. Hooks new scenes on scan, offers library/folder/retag tasks, and a "Tag Scene" task other plugins can queue for one scene -- the [stash-whisperjav-fleet](https://github.com/org0ne/stash-whisperjav-fleet) plugin does, after its completion rescan. |
| [title-scrubber](plugins/title-scrubber) | Strips performer name and bracketed identifiers from scene titles.  This is a very me-specific need, but it is provided as a plugin if you happen to structure your titles as {Performer name} - {[Uncensored,Censored,Decensored,etc]} Title {[Studio Code]} |
| [trigger-tag-gate](plugins/trigger-tag-gate) | One in-process (JavaScript) scene-update hook that starts the jasna-batch and [WhisperJAV Fleet](https://github.com/org0ne/stash-whisperjav-fleet) tasks only when a scene carries one of their trigger tags. Replaces their own Python hooks, which started Python on every scene of every bulk edit: a 40-scene bulk tag edit drops from 11 s to 0.15 s. Required by jasna-batch 0.12+ and WhisperJAV Fleet 0.4+. |
| [watch](plugins/watch) | A Browse page (Watch in the menu) for LTX releases from [jav-scout](https://github.com/org0ne/jav-scout)'s Watch catalog: poster rows of releases that are ready, being prepared, available and wanted, with search. Prepare fetches a release to the NAS and has Stash scan it as a scene tagged `Watch: trial`; play it in Stash's own player, then Drop it. Never scrapes. Needs jav-scout 0.144+. |
| [watermark-detector](plugins/watermark-detector) | Finds burned-in watermarks from Stash's preview clips on the CPU, without reading the video files. Recognises pirate re-encoder marks, studio logos and IPPA stamps from a labelled logo catalog, plus a rule for scrolling Chinese ad tickers, and tags scenes `Watermark: pirate` / `Watermark: ticker` (kinds configurable). New scenes are queued by the scan hook and checked once the scan has generated their previews. |

## Repo structure

```
plugins/
  <plugin-id>/
    <plugin-id>.yml   <- manifest; filename (minus .yml) IS the plugin id
    <plugin-id>.js
    <plugin-id>.css
    README.md
    LICENSE
```

Each plugin is self-contained and independently zipped — nothing here
requires another plugin in this repo, unless its manifest's `ui.requires`
says otherwise.

## How the source is built

`build_site.py` scans `plugins/*/`, and for each `plugins/<id>/<id>.yml`
it finds:

1. reads `name`/`description`/`version` from the manifest,
2. zips every file in that plugin's directory,
3. records the zip's sha256 and the last git commit touching that
   directory (for the build-suffixed version and date),
4. writes one `index.yml` covering every plugin found.

`.github/workflows/deploy.yml` runs that on every push to `main` and
publishes the result to GitHub Pages — same index schema
[stashapp/CommunityScripts](https://github.com/stashapp/CommunityScripts)
uses, so any stash instance that already has a source like that configured
can add this one the same way.

## Adding a new plugin

1. `mkdir plugins/<new-id>` and put `<new-id>.yml` (+ `.js`/`.css` as
   needed) in it — the manifest filename must match the directory name.
2. Add a row to the table above.
3. Push to `main`. The Actions workflow rebuilds and republishes the
   index automatically — nothing else to do.

## Local development

Symlink a plugin's folder into your stash instance's plugins directory so
edits land without reinstalling:

```bash
ln -s /path/to/stash-plugins/plugins/collection-colors /path/to/stash/config/plugins/collection-colors
```

Then in stash: **Settings → Plugins → Reload Plugins** after adding or
renaming a file; a browser refresh alone picks up CSS/JS edits.
