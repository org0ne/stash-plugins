#!/bin/bash
# stash-ffmpeg-guard: Stash's ffmpeg (Settings > System > FFmpeg path) with
# one rule: an ffmpeg run whose input is on a guarded root (the PikPak mount)
# is refused unless it is one of the cheap jobs below. Everything else that
# reads those files (sprites, image previews of the source, marker previews
# and anything unrecognised) fails at once, before ffmpeg opens the file, so
# nothing is downloaded for it, whatever a Scan or Generate has switched on.
# Every run on any other input is exec'd unchanged.
#
# Allowed from a guarded root (shapes seen in Stash v0.32, 2026-11-29):
#   - live streams for the player: -f mp4/webm/matroska/mpegts to a pipe, or
#     -f hls/webm_chunk into Stash's cache folder (HLS and DASH)
#   - video preview clips: an .mp4 into generated/tmp, scaled to 640 wide,
#     with a short -t (12 x 0.75 s by default: ~70 MB read per scene)
#   - the cover: -f image2 into generated/tmp (one frame)
#   - phash frames: BMP (-f rawvideo) to a pipe at width $PHASH_WIDTH, which
#     is fixed in Stash's code (25 frames per scene)
# Sprites use the same BMP shape at Stash's sprite_screenshot_width, so that
# setting must differ from $PHASH_WIDTH (it is 162) for them to be refused.
#
# Refusals are logged (one line each) to $GUARD_LOG.

REAL_FFMPEG=${STASH_FFMPEG_REAL:-/usr/bin/ffmpeg}
GUARD_ROOTS=${STASH_FFMPEG_GUARD_ROOTS:-/mnt/pikpak/}      # ':'-separated, each ending in /
STREAM_DIR=${STASH_FFMPEG_STREAM_DIR:-/srv/stash/cache/}  # Stash's cache path
GEN_TMP=${STASH_FFMPEG_GEN_TMP:-/srv/stash/generated/tmp/} # Stash's generated path + tmp/
GUARD_LOG=${STASH_FFMPEG_GUARD_LOG:-/srv/stash/ffmpeg-guard.log}
PHASH_WIDTH=160            # pkg/hash/videophash: screenshotSize
PREVIEW_WIDTH=640          # pkg/scene/generate: scenePreviewWidth
PREVIEW_MAX_T=30           # seconds; a clip is 0.75, a whole short video at most this

guarded="" fmt="" vf="" t="" prev=""
IFS=: read -r -a roots <<< "$GUARD_ROOTS"
for arg in "$@"; do
    case "$prev" in
        -i)
            for root in "${roots[@]}"; do
                [[ -n "$root" && "$arg" == "$root"* ]] && guarded="$arg"
            done ;;
        -f) fmt="$arg" ;;
        -vf|-filter:v) vf="$arg" ;;
        -t) t="$arg" ;;
    esac
    prev="$arg"
done

[[ -z "$guarded" ]] && exec "$REAL_FFMPEG" "$@"

out="${!#}"   # ffmpeg's output is its last argument
piped() { [[ "$out" == "pipe:" || "$out" == "pipe:1" || "$out" == "-" ]]; }
short() { [[ -n "$t" ]] && awk -v t="$t" -v m="$PREVIEW_MAX_T" 'BEGIN { exit !(t + 0 > 0 && t + 0 <= m) }'; }

case "$fmt" in
    mp4|webm|matroska|mpegts)
        piped && exec "$REAL_FFMPEG" "$@" ;;
    hls|webm_chunk)
        [[ "$out" == "$STREAM_DIR"* ]] && exec "$REAL_FFMPEG" "$@" ;;
    image2)                                                   # the cover
        [[ "$out" == "$GEN_TMP"* ]] && exec "$REAL_FFMPEG" "$@" ;;
    rawvideo)                                                 # phash, not sprites
        piped && [[ "$vf" == "scale=$PHASH_WIDTH:-2" ]] && exec "$REAL_FFMPEG" "$@" ;;
    "")                                                       # video preview clips
        [[ "$out" == "$GEN_TMP"*.mp4 && "$vf" == "scale=$PREVIEW_WIDTH:-2"* ]] && short \
            && exec "$REAL_FFMPEG" "$@" ;;
esac

{ printf '%s refused -f %s -vf %s -t %s -> %s : %s\n' "$(date '+%F %T')" "${fmt:-?}" "${vf:-?}" "${t:-?}" "$out" "$guarded" >> "$GUARD_LOG"; } 2>/dev/null
echo "stash-ffmpeg-guard: refusing to generate from $guarded (a guarded root; only streams, previews, covers and phashes are allowed)" >&2
exit 1
