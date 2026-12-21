> **Retired** — Historical documentation for Watch 0.11.0. See the [migration note](../../README.md#retired-plugins) before switching to Nagare.

# Watch

A Browse page in Stash for LTX releases you don't have yet, served from
[jav-scout](https://github.com/org0ne/jav-scout)'s Watch catalog (jav-scout
0.144 or later). It is step 4 of the "Watch in Stash" design.

**Watch** sits in the menu next to Scenes and opens `/watch`. Its rows:

| Row | What it lists |
| --- | --- |
| Ready to watch | Trials Stash has scanned. Play opens the scene. |
| Preparing | Trials on their way to the NAS, plus failed ones and those waiting for a Stash library. |
| Available LTX | Feed releases with an LTX link that aren't in Stash, newest post first. |
| Want LTX | IDs marked Want LTX in jav-scout. |

Each row scrolls sideways; **See all** turns it into a grid that loads in
pages. An open grid stays as fresh as the strips (0.8.0): every refresh (after
an action, on **Refresh**, or the timed one while a trial is on its way)
reloads the pages it has open, it reloads by itself while one of its cards has a
trial on its way, its heading counts its cards, and **Show less** or a newer
reload drops an answer still on its way. Since 0.7.0 a slider beside the search box (or the − and + keys) sets
the poster size, kept per browser, like jav-scout's thumbnail slider. The search box looks through every release jav-scout knows that has an
LTX link (ID, title, cast, other metadata), in Stash or not. Since 0.6.0 its
results come 48 at a time with **More** for the next page, and the heading
counts them ("48+"). Results of an older query never replace a newer one:
while a new query is on its way the old results are dimmed, and an answer that
arrives after you typed on is dropped. The results shown are refreshed after
an action in the panel, on **Refresh**, and every few seconds while one of
them has a trial on its way, keeping the pages already loaded.

A card opens a panel with the cover, metadata and the release's LTX sources,
best first, the way Want LTX ranks them. Pick a source (the best is chosen
for you) and press **Prepare**. jav-scout fetches it to
`<staging>/watch/<PikPak|SABnzbd|JDownloader>/<ID>` on the NAS, Stash scans
that folder, and the scene is tagged **Watch: trial**. The card follows the
trial until it is ready, then shows **Play**.

**Watch now** (needs jav-scout 0.145) plays the release at once, without
subtitles, streamed through jav-scout's Watch stream (`/srv/watch-stream`,
a Stash library, since jav-scout 0.146): a torrent from PikPak (each play a
metered PikPak read), or since 0.3.0 (jav-scout 0.148) an Easynews post of
whole videos, with no download at all. **Prepare** on a Watch now trial puts
a copy on the NAS for subtitles (PikPak: copied, then deleted there;
Easynews: downloaded by SABnzbd while it keeps streaming), and the scene stays.

- **Retry** picks up a failed trial, or one that waited for its Stash library.
- **Drop** deletes the trial: its file on the NAS, its Stash scene and any
  PikPak download. Since 0.5.0 (jav-scout 0.150) the confirm lists what jav-scout
  will actually delete and keep: a scene that also holds a file in your library
  stays (only the trial's copy leaves it), a Watch now trial from Easynews has
  nothing downloaded, and a download still running in SABnzbd or JDownloader is
  named, because Drop doesn't stop it.
- **Keep** (0.4.0, needs jav-scout 0.149) files a trial into your library:
  javinizer scrapes it with the LTX profile and it lands in Jasna DL, the way
  a downloaded LTX copy does. Stash takes it as the same file moved, so the
  scene keeps its play history; the Watch tag and the trial go. On a Watch
  now trial, Keep prepares it on the NAS first and keeps it once that copy is
  in. A trial Stash matched to a scene you already own has no Keep (Drop it).
  The scene page's strip has Keep too. Since 0.5.0 (jav-scout 0.150) Keep
  files a multi-part trial as one movie, when the parts' names share a root (as
  an Accept reads them): they are numbered `<ID>-pt1`, `-pt2`... for javinizer.
  Separate copies of the movie in one download are still refused.

The panel lists the release's screenshots under its description (0.7.0). The
cover or a screenshot opens them full screen, as jav-scout's photo viewer
does: the arrow keys, a click on the picture or a swipe step through the cover
and screenshots; the wheel, a pinch or a double click/tap zooms and a drag pans;
Esc, a click beside the picture or a swipe down closes the viewer, and the panel stays.

The panel has a **Subtitles** section (0.10.0, needs jav-scout 0.151): for the
trial's scene and your own copy, the subtitles beside the video (WhisperJAV's
in green, including the `ja.pass1` files Stash doesn't list), whether
subtitle-sync carried them from a replaced copy, and the WhisperJAV fleet's
work on it: queued (with how many are ahead in its job), running on which
agent and for how long, or failed with the reason. Work on other files of the
ID (the Translate staging folder) is listed too. It refreshes every 30 s
while WhisperJAV has something queued or running. The scene strip adds a short
line ("subtitles: co · WhisperJAV running on rtx3060"). It only shows: queuing
is still the WhisperJAV: Queue tag.

The panel shows where a trial plays from (streaming from PikPak or Easynews,
or its copy on the NAS and which client fetched it) and marks the trial's own
source in the list. A multi-part trial has a **Play part N** button for each
part, each its own scene.

A trial's scene page has a strip saying it is a Watch trial, with **Back to
Watch**, **Keep** and **Drop**; it also says where the trial plays from,
which part of a multi-part trial the scene is, and when the scene is one of
yours that the trial's copy joined.

When jav-scout can't be reached (no connection, or a 502/503/504 or
Cloudflare 52x/530 while it restarts), the page, the panel and a trial's
scene strip say so and try again by themselves (0.9.0): after 2, 4, 8, 15 and
30 s, then every minute, and at once when the browser is back online, the tab
is shown again or the window gets focus. **Retry now** skips the wait. Once
jav-scout answers, polling picks up where it was (rows, open grids, the
search, a running trial). Other errors (a wrong token, a refusal) are shown and
not retried, and an action (Prepare, Keep, Drop) is never repeated by itself.

**Browse** (0.11.0, needs jav-scout 0.152) opens a bar over the page: pick the
row (Available LTX, Want LTX, Ready, Preparing), sort it (newest post,
release date, rating, title, size, resolution, runtime, ID; the arrow flips the
order), and filter it by picture (720p, 1080p and up, 4K), by whether you own
it, without streaming rips, and by cast, studio, genre and series, each with a
list of the row's names and counts to pick from (type and press Enter, or pick
one). Filters show as chips, × removes one, **Clear** removes them all. The
search box searches within the browse. The results come 48 at a time with a
count, refresh like the other rows, and live in the page's address, so Back
and Forward step through them and a filtered view can be bookmarked. In a
card's panel the cast, studio, genres and series are links that browse
Available LTX by them.

The page never scrapes. Covers and titles are what jav-scout already holds;
a release without javinizer metadata says that a Lookup in jav-scout would
fill it in.

## Reaching jav-scout

The page calls jav-scout's `/api/watch/...` from the browser.

- **Stash over plain HTTP (on the LAN):** it calls jav-scout's own address,
  setting **jav-scout URL (plain-HTTP Stash)**, default
  `http://192.168.11.232:8790`. jav-scout answers CORS requests from Stash's
  own addresses (0.144). The address must be in `ui.csp.connect-src` in
  `watch.yml`.
- **Stash over HTTPS (the tunnel domain):** a page on HTTPS can't call plain
  HTTP. Route the path `/api/watch/` on the Stash hostname to jav-scout
  (`http://192.168.11.232:8790`), the way `/jasna` reaches the bridge. Leave
  **jav-scout URL (HTTPS Stash)** empty and the page uses that same-origin path.
  Only `/api/watch/` goes to jav-scout; everything else stays with Stash.

When the path is reachable from outside, set `WATCH_TOKEN` in jav-scout's
`.env` and the same value in this plugin's **Watch token** setting. The page
sends it as `X-Watch-Token`.

## Notes

- The page is at `/watch`, not `/plugin/watch`: Stash's server owns
  `/plugin/<id>/` for plugin files, so a reload there would 404.
- The menu link is a copy of Stash's own Scenes link, added to the page as
  plain HTML. Patching `MainNavBar.MenuItems` runs on every render, and a
  shape mismatch there blanks the whole app.
- On a scene page the plugin asks Stash for the scene's tags once per scene,
  not on every change the player makes to the page.
