# Campaign Extracted

A small Windows desktop app for browsing the mission dialogue/script of
*Halo: Campaign Evolved* straight out of the game's `.pak` files, and
playing or exporting the matching voice-over line as a `.wav`.

It reads the game's files directly and writes nothing back to them --
read-only, for personal/offline use against files you already own.

## Download

Grab the latest build from the [Releases page](../../releases):

- **Don't have Python?** Download `CampaignExtracted-*-windows.zip`, unzip it
  anywhere, and run `CampaignExtracted.exe`.
- **Have Python?** Use the "Source code" zip under the same release (or just
  clone this repo) and follow "Setup"/"Running" below.

Either way, retoc/repak/vgmstream get downloaded and checksum-verified on
first launch -- see "Project layout" below.

## Requirements

- Windows (the tools fetched into `tools/` on first launch are Windows binaries)
- Python 3.10+ (only if running from source)
- The game installed locally (any folder containing `Meteorite\Content\Paks`)
- An internet connection the first time you run it (to download retoc/repak/vgmstream -- see "Project layout" below); none needed after that

## Setup

```
pip install -r requirements.txt
```

## Running

```
python campaign_extracted.pyw
```

The first time, it asks you to pick the game's **install folder** (the one
containing `Meteorite\Content\Paks` -- not the Paks folder itself, though
pointing straight at that also works). That folder is remembered in
`config.json` next to this script, so later launches skip straight to
loading. Use the **"Change Game Folder..."** button in the app to point at
a different install later.

Startup takes roughly a minute: the game's dialogue/event assets have to
be re-extracted and parsed fresh every launch (see "How it works" below
for why). Audio lookups themselves are fast and lazy -- nothing extra
happens at startup on their account.

If something goes wrong, check `app.log` in this folder -- it's rewritten
fresh every run and error dialogs in the app point back to it.

## How it works

The game stores things in two very different ways, so the pipeline has
two matching halves:

1. **Dialogue & event assets** live in the game's normal IoStore
   containers (`.utoc`/`.ucas`). `pak_tools.py` shells out to
   [retoc](https://github.com/trumank/retoc) to list and extract just the
   subtitle and Wwise-event assets (about a thousand small files, not the
   whole game) into a scratch folder -- this is the one-time-per-launch
   cost, since retoc has no batch-extract option and each file is its own
   subprocess call (parallelized, but still bound by ~1000 process spawns).
   `build_database.py` then parses those into a chapter -> line database,
   matching each subtitle line to its Wwise event and the exact `.wem`
   audio id + language it plays.

2. **Voice-over audio media** (`.wem` files) is *not* reachable through
   the IoStore containers at all -- it lives in classic `.pak` siblings
   instead, one `.pak` per language (confirmed empirically: e.g.
   `pakchunk2-Windows.pak` is English(US), `pakchunk9-Windows.pak` is
   Polish, etc.), plus one pak holding a small language-agnostic pool.
   Since build_database already extracted the *exact* language + subdir +
   id a line needs straight out of its event asset, there's nothing to
   index up front: `pak_tools.get_file()` (a thin wrapper around
   `repak get`) can attempt a fully-qualified path directly against a pak
   with no prior listing, and fails in ~40ms if it's not there. So a
   line's audio is found by constructing that exact path and firing it at
   every classic `.pak` in parallel -- whichever one answers is the right
   one, and it's remembered for the rest of the session so later lines in
   the same language skip straight to it (see `content_source._extract_wem`).

   Not every language has its own dub, though: spot-checked against a
   random sample of lines, Polish and Portuguese(Brazil) audio is
   byte-for-byte identical to English(US) for every line tested -- that's
   the game shipping an English fallback recording under those languages'
   ids, not a bug here. The subtitle *text* for those languages is
   properly translated regardless (see next point).

3. **Subtitle text**, confusingly, is *not* localized in the "Scripted"
   subtitle assets `build_database.py` parses -- those only ever hold the
   source (English) string. Per-language translations live entirely
   separately, in Unreal's standard `.locres` localization tables
   (`Content/Localization/Subtitles/<culture>/Subtitles.locres`, one file
   per culture, itself living in the classic paks like the audio does).
   `locres.py` implements that binary format from scratch (reverse
   engineered and verified byte-for-byte against this game's files -- see
   its module docstring for the exact layout). Handy coincidence: its keys
   are the exact same `line_id` strings build_database already extracts,
   so `content_source._load_subtitle_text()` just extracts one
   `Subtitles.locres` per language present (via the same pak-probing
   trick as audio) and does a straight dict lookup -- no cross-referencing
   needed.

Playing or exporting a line extracts its `.wem` this way and converts it
to `.wav` with [vgmstream](https://github.com/vgmstream/vgmstream).

```
Paks/*.utoc,*.ucas          --retoc-->       subtitle/event .uasset       --build_database-->  chapter/line DB (English text + per-language wem ids)
Paks/*.pak (any, probed)    --repak get-->   .wem                        --vgmstream-->        .wav
Paks/*.pak (any, probed)    --repak get-->   Subtitles.locres (per lang) --locres.py-->        per-language text, merged into the same DB
```

## Project layout

```
campaign_extracted.pyw   PySide6 UI: chapter list, search, per-line play/save/stop, game-folder config
content_source.py     Orchestrates pak_tools/build_database/locres; on-demand per-language audio + text lookup
build_database.py     Parses extracted subtitle/event assets into the line database (source/English text + wem ids)
locres.py             Binary parser for Unreal's .locres localization format (per-language subtitle text)
pak_tools.py          Subprocess wrappers around retoc.exe, repak.exe, and vgmstream-cli.exe
tool_fetch.py          Downloads + SHA256-verifies retoc/repak/vgmstream into tools/ on first launch (not vendored, see below)
applog.py             Shared logging setup (app.log) + shared path constants (incl. config.json)
tools/                retoc, repak, vgmstream -- fetched on first run, not committed to this repo (each has its own license)
config.json            Remembers the last-picked game install folder (not version-controlled)
_cache/               Per-run scratch data (extracted assets, converted audio) -- wiped on clean exit
```

`tools/` isn't part of this repo -- `tool_fetch.py` downloads pinned, SHA256-verified
releases of [retoc](https://github.com/trumank/retoc), [repak](https://github.com/trumank/repak),
and [vgmstream](https://github.com/vgmstream/vgmstream) straight from their GitHub releases
the first time the app runs, and reuses them on every launch after that. This app has no
license or right to redistribute RAD Game Tools' Oodle compression library
(`oo2core_9_win64.dll`), and it turns out this game's paks don't need it anyway --
retoc/repak both extract everything fine without it, so it's never fetched or used here.

## Known limitations

- Windows-only (fetched tool binaries + `.pyw` launch).
- The one-pak-per-language layout was reverse-engineered empirically
  against one build of the game; if a future patch changes the *prefix*
  paths are stored under (currently `Meteorite/Content/WwiseAudio/Media`),
  `content_source.MEDIA_PATH_PREFIX` is the place to look. Which physical
  `pakchunk*` holds which language can already change freely between
  patches without any code changes, since that's discovered at runtime.
- `locres.py` only understands .locres versions 2+ ("Optimized" -- what
  this game ships). Older-format files would need `MIN_SUPPORTED_VERSION`
  extended, not just bumped.
- `content_source.LOCRES_CULTURE_BY_LANGUAGE` maps each display language
  name to its locres culture-code folder (e.g. `Portuguese(Brazil)` ->
  `pt-BR`); a language added in a future patch would need an entry there
  before its subtitle text (not audio) shows up.
- Nothing here is redistributed -- it only ever reads files from a game
  install you already have locally.
