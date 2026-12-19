# Trigger Tag Gate

One scene-update hook, written in JavaScript so it runs inside Stash. It
starts the [jasna-batch](../jasna-batch) and
[WhisperJAV Fleet](https://github.com/org0ne/stash-whisperjav-fleet) tasks
only when a scene carries one of their trigger tags.

## Why

Stash runs every plugin's `Scene.Update.Post` hook once for each scene in a
bulk edit, one after another, before the edit returns. Both plugins are
Python, so each of their hooks paid for a Python start-up on every scene,
even though they almost never had anything to do:

| per scene of a bulk edit | before | with the gate |
| --- | --- | --- |
| jasna-batch hook (0.11.1) | 0.15 s | none |
| WhisperJAV Fleet hook | 0.12 s | none |
| trigger-tag-gate | none | in-process |

## What it does

For each scene update:

1. If the update didn't touch `tag_ids`, it stops: a trigger can't have been
   added.
2. Otherwise it looks up the scene's tags and both plugins' settings in one
   in-process GraphQL query.
3. On a match, it queues the plugin's task:

| plugin | trigger tag | task |
| --- | --- | --- |
| jasna-batch | `Jasna-Batch Queue: <preset>` for each configured preset (also the pre-0.5.0 `Jasna: <preset>`) | **Queue tagged scenes**: one sweep covers every tagged scene, so a second sweep is not queued while one is still waiting |
| whisperjavFleet | its *Trigger tag name* setting (default `WhisperJAV: Queue`) | **Queue Scene** with `scene_id` |
| av1-compress | `AV1: queue` | **Queue tagged scenes** (one sweep) |
| av1-compress | `AV1: restore` | **Restore tagged scenes** (one sweep) |

For each new scene (`Scene.Create.Post`, since 0.2.0): if av1-compress's
*Auto-queue new scenes* is on and the scene has a file under its *Roots*
setting (or Roots is blank), it queues av1-compress **Queue new scene** with
`scene_id`. While the switch is off, a new scene costs one in-process query.

Each task checks the tag again before it acts, so a false match does
nothing.

## Requirements

- jasna-batch 0.12.0+, WhisperJAV Fleet 0.4.0+, and av1-compress (any version). Those versions have no
  hook of their own. With older versions both their hook and this gate would
  run.
- Disable this plugin and the trigger tags stop working: tagged scenes wait
  until jasna-batch's **Queue tagged scenes** is run by hand.

## Tests

`node tests/gate.test.js` runs the script with Stash's `input`, `gql` and
`log` mocked.
