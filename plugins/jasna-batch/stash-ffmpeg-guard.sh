#!/bin/bash
# stash-ffmpeg-guard: Stash's ffmpeg (Settings > System > FFmpeg path) with
# one rule: an ffmpeg run whose input is on a guarded root (the PikPak mount)
# is refused unless it is a live stream for the player. Covers, previews,
# image previews, sprites, phashes, marker previews and screenshots of those
# files fail at once, before ffmpeg opens the file, so nothing is downloaded
# for them, whatever a Scan or Generate has switched on. Every other run is
# exec'd unchanged.
#
# Streams are recognised by their output: -f mp4/webm/matroska/mpegts to a
# pipe (the plain transcodes), or -f hls/webm_chunk into Stash's cache folder
# (HLS and DASH). Generated files go to the generated folder or to a pipe as
# images, so they never match. Shapes seen from Stash v0.32 (2026-11-27).
#
# Refusals are logged (one line each) to $GUARD_LOG.

REAL_FFMPEG=${STASH_FFMPEG_REAL:-/usr/bin/ffmpeg}
GUARD_ROOTS=${STASH_FFMPEG_GUARD_ROOTS:-/mnt/pikpak/}      # ':'-separated, each ending in /
STREAM_DIR=${STASH_FFMPEG_STREAM_DIR:-/srv/stash/cache/}  # Stash's cache path
GUARD_LOG=${STASH_FFMPEG_GUARD_LOG:-/srv/stash/ffmpeg-guard.log}

guarded=""
fmt=""
prev=""
IFS=: read -r -a roots <<< "$GUARD_ROOTS"
for arg in "$@"; do
    case "$prev" in
        -i)
            for root in "${roots[@]}"; do
                [[ -n "$root" && "$arg" == "$root"* ]] && guarded="$arg"
            done ;;
        -f) fmt="$arg" ;;
    esac
    prev="$arg"
done

[[ -z "$guarded" ]] && exec "$REAL_FFMPEG" "$@"

out="${!#}"   # ffmpeg's output is its last argument
case "$fmt" in
    mp4|webm|matroska|mpegts)
        [[ "$out" == "pipe:" || "$out" == "pipe:1" || "$out" == "-" ]] && exec "$REAL_FFMPEG" "$@" ;;
    hls|webm_chunk)
        [[ "$out" == "$STREAM_DIR"* ]] && exec "$REAL_FFMPEG" "$@" ;;
esac

{ printf '%s refused -f %s -> %s : %s\n' "$(date '+%F %T')" "${fmt:-?}" "$out" "$guarded" >> "$GUARD_LOG"; } 2>/dev/null
echo "stash-ffmpeg-guard: refusing to generate from $guarded (a guarded root; only live streams are allowed)" >&2
exit 1
