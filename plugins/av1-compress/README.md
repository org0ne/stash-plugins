# AV1 Compress

Re-encodes scenes to AV1 on [av1-worker](https://github.com/org0ne/av1-worker), which runs an Intel Arc GPU (`av1_qsv`). Each file gets the lowest bitrate that still reaches a **target VMAF** against the original (97.5 by default; adjustable). The file is replaced only when the result is clearly smaller. The scene keeps its id, path, filename and metadata.

## How it works

- **The worker does the encoding.** For each file it:
  1. Searches for a quality setting on short samples.
  2. Encodes the whole file.
  3. Verifies the result: streams, frame count, a full decode, and VMAF on 12 fresh 6 s windows. Their mean must reach **Verify VMAF** (default: the target − 0.5), and no window may fall below **Verify floor** (default: the target − 2.5).
  4. Swaps the new file in place, moving the original into its trash root (`z_trash/<library folder>/<same path>`).
  5. Rescans the scene in Stash and tags it `AV1: compressed`, `AV1: skipped` (with a reason in its log) or `AV1: failed`.
- **A narrow verify miss asks you** (av1-worker 0.5.0+). If the mean or the floor misses by no more than **Review band** (1%), the encode is kept and the scene is tagged `AV1: needs review`. An orange **AV1 review N** notice appears in the Stash navbar; it opens the queue page. There, **Needs your decision** shows each verify window's score, with links to the AV1 encode and to the original in Stash at that spot, and two buttons:
  - **Keep AV1** swaps the encode in.
  - **Keep original** deletes the encode and tags the scene skipped.

  Undecided reviews are dropped after 14 days, and the job fails. A bigger miss is rejected.
- **The plugin** queues scenes, restores originals, purges the trash and reports the worker's status.
- **Files that can't get small enough are skipped after about a minute.** A probe below the target that is already above the size limit ends the search. These are typically sources that are already compressed about as far as their content allows; many 60 fps files are like this.

## Queue page

The worker serves a live page at `<Worker URL>/queue` (av1-worker 0.2.0+), linked under the Worker URL setting. It shows:
- the running file, with its stage, encode progress and ETA, and the quality probes so far;
- the queue in run order;
- finished jobs with their result or reason, and each job's log.

Anyone on the LAN can view it. Pause, Resume, Cancel and Retry ask for the worker token once and remember it in that browser.

## Tags (under `AV1`)

| Tag | Set by | Meaning |
|---|---|---|
| `AV1: compressed` | worker | file replaced; original in the trash root until Purge |
| `AV1: skipped` | worker | not worth it (can't reach the target below the size limit), or already AV1 |
| `AV1: failed` | worker | error or failed verification; the original was never touched |
| `AV1: needs review` | worker | verify missed narrowly; waiting for Keep AV1 / Keep original on the queue page |
| `AV1: queue` | you | queue this scene (even one skipped, failed or compressed before) |
| `AV1: restore` | you | put the original back |
| `AV1: restored` | plugin | original back; the scene is left out of later runs |

Any `AV1: ...` tag keeps a scene out of the "eligible" set.

## Triggers

These need [trigger-tag-gate](../trigger-tag-gate) 0.2.0+, which runs inside Stash, so bulk edits and scans don't start Python per scene.

- **Tags:** adding `AV1: queue` or `AV1: restore` runs "Queue tagged scenes" or "Restore tagged scenes".
- **Auto-queue new scenes** (setting, off by default): every scene Stash creates under the roots is queued. The worker waits until the file has stopped changing.

## Settings

| Setting | Default | |
|---|---|---|
| Worker URL | `http://192.168.11.92:8795` | |
| Worker token | | the worker's `[server] token` |
| Target VMAF | 97.5 | sent with each job and recorded in its result |
| Verify VMAF | target − 0.5 | the verify windows' mean must reach this |
| Verify floor | target − 2.5 | no verify window may score below this |
| Review band (%) | 1 | a miss up to this asks for a decision; 0 = always reject |
| Maximum size | 0.75 | `0.75` or `75%` of the original's video |
| Skip above fps | off | |
| Auto-queue new scenes | off | |
| Batch size | 10 | for "Queue highest-bitrate scenes" |
| Purge minimum age (days) | 7 | |
| Roots | the worker's | narrow only |

## Tasks

- **Check settings:**
  - Worker reachable, token accepted, tools present.
  - Roots inside a library. If the trash root is a library too, the originals show up there as scenes of their own once it's scanned. That's handy for comparing, and after a Purge, Stash's Clean task removes them.
  - trigger-tag-gate enabled.
  - Creates the tags and counts the eligible scenes.
- **Status:** the worker's queue and its last 30 results.
- **Queue highest-bitrate scenes** (with a dry run): the first batch, to check by eye.
- **Queue all eligible scenes** (with a dry run).
- **Queue tagged scenes**, **Restore tagged scenes** (with a dry run).
- **Purge originals** (with a dry run): deletes trashed originals older than the minimum age. Only files the worker's undo log names are touched. A purged scene can't be restored.
- **Pause worker**, **Resume worker.**

## Rollout

1. Run "Check settings", then "Queue highest-bitrate scenes (dry run)", then "Queue highest-bitrate scenes".
2. Compare the results by eye against the originals in the trash root. To undo one, tag it `AV1: restore`.
3. Then run "Queue all eligible scenes" and turn on "Auto-queue new scenes".

## Tests

```sh
python3 -m unittest discover -s tests
```
