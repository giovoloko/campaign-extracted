"""
Glue between the Paks folder and the rest of the app.

- list_and_bucket(): lists every pak entry once (fast, no extraction at
  all) and buckets the subtitle/event/bark targets by chapter or bark
  character+category using nothing but their virtual path/filename --
  chapter and bark identity are both fully spelled out in path/filename
  text (confirmed empirically: event folders look like ".../Events/
  scripted/VO_SCR_M14DLC3/...", bark filenames look like "Play_VO_SYS_
  default_11involuntary_pain_mjr_00030_Williams.uasset"), so the nav tree
  can show real chapter/character names and target counts with zero
  subprocess calls.

  Nothing is extracted here -- not even chapter dialogue text. The whole
  pak set has ~15,373 subtitle/event/bark targets, each needing its own
  retoc subprocess call (no batch API exists -- see pak_tools.py); pulling
  all of that eagerly is what used to make a first launch take upwards of
  ten minutes. Everything is instead extracted lazily, one chapter or one
  bark category at a time, only when the user actually opens it in the
  nav tree (load_chapter / load_bark_category below) -- a few dozen to a
  few hundred files at a time instead of fifteen thousand, and nothing
  ever gets pulled to disk that wasn't asked for.

  Audio media (.wem) turned out to live in a classic .pak file that isn't
  reachable through the game's normal IoStore containers at all (confirmed
  empirically: zero ".wem" paths anywhere in the live IoStore listing, and
  retoc's to-zen conversion of that pak produced nothing real either). It's
  read directly with repak instead, which handles classic .pak natively --
  no conversion step needed, just plain path strings and single-file reads.

- resolve_wav/export_wav(): given a line's wem id/subdir/language, extracts
  the matching .wem with repak, converts it with vgmstream, and hands back
  a ready .wav path.

  The classic paks are split one-per-language (confirmed empirically:
  pakchunk1-Windows.pak holds only German media under .../Media/German/...,
  pakchunk2 only English(US), etc.), plus one pak (pakchunk0) holding a
  generic pool with no language subfolder at all. Which pakchunk number
  maps to which language isn't something worth indexing up front, though:
  build_database already tells us exactly which language+subdir+id a line
  needs, and `repak get` can attempt a fully-qualified path against a pak
  directly (no prior listing needed) and fails in ~40ms if it's not there
  -- so a line's audio is found by just trying the constructed path against
  every classic pak in parallel and keeping whichever one says yes, then
  remembering that pak for the rest of the session so later lines in the
  same language skip straight to it.

  One wrinkle found while investigating why some languages "sound like
  English": for a handful of languages (confirmed for Polish and
  Portuguese(Brazil) across a random sample of lines -- 100% of the sample)
  the per-language .wem is byte-for-byte identical to the English one. This
  isn't a bug here -- the game's own audio simply doesn't have a unique dub
  for those languages and reuses the English recording, while the subtitle
  text is still properly translated (see ensure_language below).

  Deliberately not cached across plays, either -- extraction+conversion is
  fast enough (well under a second) that caching just accumulates files on
  disk nobody asked to keep. See resolve_wav's own docstring.

- ensure_language(): populates entry['subtitles'][language] for one
  language at a time, straight from the game's own Subtitles.locres
  per-culture localization tables (the 'Scripted' subtitle assets only
  ever hold the source/English text -- see SOURCE_LANGUAGE). Only the
  language actually being viewed is ever fetched, not every language
  present in a chapter's wems, since most sessions only ever look at one.

- _assign_chapter_names(): chapter display names ("343 Guilty Spark", "The
  Silent Cartographer", ...) come straight from the game's own data, not a
  hardcoded list. Meteorite/Content/UI/Data/DT_MissionRichPresence.uasset
  is a small DataTable whose 13 row names (e.g. 'A15', 'B30', 'E30') are,
  in table order, exactly the game's 13 real chapters in campaign order
  (M01-M10, M12-M14 -- there's no M11; confirmed empirically). Zipped
  against the chapters sorted the same way, each row name is then the key
  into Game.locres (Content/Localization/Game/<culture>/Game.locres --
  same per-culture .locres mechanism as Subtitles.locres, just a different
  table) for that chapter's real, officially localized name. Falls back to
  the folder-suffix-derived label (see build_database.humanize) for any
  chapter this doesn't cover, so a modded/different pak set still gets
  something sensible instead of breaking.

Per-run scratch data lives in ./_cache (wiped on clean exit via
cleanup_cache()). app.log is separate and always persists.
"""
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed

import pak_tools
import build_database as bdb
import locres
from applog import logger, CACHE_DIR

SUBTITLE_HINT = 'audio/transcription/subtitles/scripted'
EVENTS_HINT = 'wwiseaudio/events/scripted'
# Non-dialogue barks (idle/exclaim/pain/etc.) -- see index_systemic_barks in
# build_database.py. Never referenced by any Subtitles asset, so they need
# their own extraction hint alongside EVENTS_HINT.
SYSTEMIC_HINT = 'wwiseaudio/events/systemic'
# The one small DataTable that lets chapter names come from the game's own
# data instead of a hardcoded list -- see _assign_chapter_names.
MISSION_TABLE_HINT = 'ui/data/dt_missionrichpresence'

# Exact-case pak-relative prefix under which every classic audio pak stores
# its .wem media (confirmed empirically against every classic pak in the
# Paks folder). repak needs an exact-case path match.
MEDIA_PATH_PREFIX = 'Meteorite/Content/WwiseAudio/Media'

# Exact-case pak-relative folder holding one Subtitles.locres per language
# (see ensure_language). The subfolder names are Unreal culture codes, not
# the display names used elsewhere in this app, hence the lookup table.
LOCRES_PATH_PREFIX = 'Meteorite/Content/Localization/Subtitles'

# Same idea, different table: this one holds general UI/menu text rather
# than dialogue subtitles -- see _assign_chapter_names.
GAME_LOCRES_PATH_PREFIX = 'Meteorite/Content/Localization/Game'

# The language build_database's parse already gets entry['text'] in, straight
# from the 'Scripted' subtitle .uasset -- see ensure_language for why that
# means this one language never needs a locres fetch at all.
SOURCE_LANGUAGE = 'English(US)'

LOCRES_CULTURE_BY_LANGUAGE = {
    'English(US)': 'en',
    'German': 'de-DE',
    'Spanish(Spain)': 'es-ES',
    'Spanish(Mexico)': 'es-MX',
    'French(France)': 'fr-FR',
    'Italian': 'it-IT',
    'Japanese': 'ja-JP',
    'Korean': 'ko-KR',
    'Polish': 'pl-PL',
    'Portuguese(Brazil)': 'pt-BR',
    'Chinese(PRC)': 'zh-CN',
    'Chinese(Taiwan)': 'zh-TW',
}

# retoc/repak have no batch-extract option -- each call is a separate
# process. They're I/O/process-spawn bound (subprocess.run releases the GIL
# while waiting), so plain threads give real parallelism here.
EXTRACT_WORKERS = min(24, (os.cpu_count() or 4) * 3)
# Probing every classic pak for a wem is cheap (~40ms/attempt, fails fast)
# and only happens once per language per session, so a wider pool is fine.
PROBE_WORKERS = 32


def cleanup_cache():
    shutil.rmtree(CACHE_DIR, ignore_errors=True)
    logger.info(f'cleaned up {CACHE_DIR}')


def _rel_from_content(path):
    """Map a virtual pak path down to a Content/-relative *disk* path, so
    extracted files land in the layout build_database.py expects
    (Audio/Transcription/Subtitles/Scripted/..., WwiseAudio/Events/Scripted/...).

    Handles both a literal disk-style path containing ".../Content/..."
    and Unreal's virtual "/Game/..." mount point, and appends .uasset if
    the path came in extension-less (package-path style).
    """
    norm = path.replace('\\', '/')
    low = norm.lower()

    rel = None
    game_pos = low.find('/game/')
    if game_pos != -1:
        rel = norm[game_pos + len('/game/'):]
    else:
        content_pos = low.find('content/')
        if content_pos != -1:
            rel = norm[content_pos + len('content/'):]

    if rel is None:
        rel = norm.lstrip('/')

    if not os.path.splitext(rel)[1]:
        rel += '.uasset'

    return rel


class Cancelled(Exception):
    """Raised out of list_and_bucket/load_chapter/load_bark_category when
    should_cancel() returns true, so callers can tell a deliberate stop
    apart from a real failure."""
    pass


def _check_cancel(should_cancel):
    if should_cancel and should_cancel():
        raise Cancelled()


def _split_after(path, hint):
    """path's first path segment after `hint` (case-insensitively), e.g.
    _split_after('.../Events/scripted/VO_SCR_M14DLC3/x/Play_Y.uasset',
    EVENTS_HINT) -> 'VO_SCR_M14DLC3'. That segment alone carries the
    chapter or bark identity for every target this module cares about, so
    it can be read straight out of `retoc list` output with no extraction."""
    idx = path.lower().find(hint)
    rest = path[idx + len(hint):].lstrip('/')
    seg, _, _tail = rest.partition('/')
    return seg


def _new_chapter(code):
    return {'code': code, 'name': '', 'entries': None, 'event_targets': [],
            'subtitle_target': None, 'loaded': False}


def _mcode_sort_key(code):
    """Same ordering as campaign_extracted.pyw's chapter_sort_key (M01 <
    M02 < ... < M10 < M12 < M13 < M14) -- duplicated rather than imported
    since this module shouldn't depend on the UI layer, and it's one line."""
    m = re.search(r'\d+', code)
    return int(m.group()) if m else 999


def _assign_chapter_names(paks_dir, chapters, media, mission_table_target, report):
    """Overwrites each chapter's folder-derived fallback name with the
    game's real, officially localized mission name -- see module
    docstring. Best-effort: leaves the fallback in place (never raises) if
    the mission table is missing, Game.locres can't be found, or the row
    count doesn't match what we expect -- a modded/different pak set
    shouldn't break chapter naming, just make it slightly less pretty."""
    if not mission_table_target:
        report('no mission-name table found -- using folder-derived chapter names')
        return

    tmp_root = os.path.join(CACHE_DIR, 'content')
    cid, container, p = mission_table_target
    out_path = os.path.join(tmp_root, _rel_from_content(p))
    if not pak_tools.get_chunk(paks_dir, cid, out_path, container=container):
        report('failed to extract mission-name table -- using folder-derived chapter names')
        return
    try:
        codes = bdb.parse_mission_rich_presence_codes(open(out_path, 'rb').read())
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass

    ordered_chapter_codes = sorted(chapters, key=_mcode_sort_key)
    if len(ordered_chapter_codes) != len(codes):
        report(f'mission table has {len(codes)} rows but found {len(ordered_chapter_codes)} '
               'chapters -- counts disagree, using folder-derived chapter names instead')
        return

    culture = LOCRES_CULTURE_BY_LANGUAGE.get(SOURCE_LANGUAGE)
    dest = os.path.join(CACHE_DIR, 'locres', f'{culture}-game.locres')
    rel = f'{GAME_LOCRES_PATH_PREFIX}/{culture}/Game.locres'
    if not _probe_paks(media['pak_paths'], [rel], dest):
        report('no Game.locres found -- using folder-derived chapter names')
        return
    try:
        text_by_key = locres.parse_flat(open(dest, 'rb').read())
    except Exception:
        logger.exception('failed to parse Game.locres for chapter names')
        return
    finally:
        try:
            os.remove(dest)
        except OSError:
            pass

    for chapter_code, level_code in zip(ordered_chapter_codes, codes):
        name = text_by_key.get(level_code.lower())
        if name:
            chapters[chapter_code]['name'] = name


def list_and_bucket(paks_dir, progress_cb=None, should_cancel=None):
    """Fast startup pass -- see module docstring. Nothing is extracted here
    at all, just listed and bucketed by path/filename text. Returns
    (chapters, barks, media):
      chapters: {code: {'name', 'entries' (None until load_chapter runs),
                         'event_targets', 'subtitle_target', 'loaded'}}
      barks:    {character: {category: {'targets', 'entries' (None until
                              load_bark_category runs)}}}
      media:    {'pak_paths', 'lang_pak_cache', 'locres_by_lang'}
    """
    last_percent = 0

    def report(msg, percent=None):
        nonlocal last_percent
        if percent is not None:
            last_percent = percent
        logger.info(msg)
        if progress_cb:
            progress_cb(msg, last_percent)

    report('Listing pak contents...', 0)
    all_paths = pak_tools.list_paths(paks_dir)
    report(f'  {len(all_paths)} total entries', 50)
    _check_cancel(should_cancel)

    chapters = {}
    barks = {}
    mission_table_target = None

    for item in all_paths:
        _cid, _container, p = item
        low = p.lower()
        if SUBTITLE_HINT in low:
            seg = _split_after(p, SUBTITLE_HINT)
            stem = os.path.splitext(seg)[0]
            code, suffix = bdb.chapter_code_and_suffix(stem)
            if not code:
                continue
            ch = chapters.setdefault(code, _new_chapter(code))
            if suffix and not ch['name']:
                ch['name'] = bdb.humanize(suffix)
            ch['subtitle_target'] = item
        elif EVENTS_HINT in low:
            seg = _split_after(p, EVENTS_HINT)
            code, suffix = bdb.chapter_code_and_suffix(seg)
            if not code:
                continue
            ch = chapters.setdefault(code, _new_chapter(code))
            if suffix and not ch['name']:
                ch['name'] = bdb.humanize(suffix)
            ch['event_targets'].append(item)
        elif SYSTEMIC_HINT in low:
            character, category, _num = bdb.bark_identity_from_filename(os.path.basename(p))
            if not character:
                continue
            bucket = barks.setdefault(character, {}).setdefault(category, {'targets': [], 'entries': None})
            bucket['targets'].append(item)
        elif MISSION_TABLE_HINT in low:
            mission_table_target = item

    pak_paths = [os.path.join(paks_dir, f) for f in os.listdir(paks_dir) if f.lower().endswith('.pak')]
    if not pak_paths:
        logger.error(f'no classic .pak files found in {paks_dir}')
    media = {'pak_paths': pak_paths, 'lang_pak_cache': {}, 'locres_by_lang': {}}

    # Folder-suffix names above are just a fallback -- this overwrites them
    # with the game's real, officially localized mission names wherever it
    # can (see _assign_chapter_names and the module docstring).
    _assign_chapter_names(paks_dir, chapters, media, mission_table_target, report)

    total_bark_lines = sum(len(b['targets']) for cats in barks.values() for b in cats.values())
    total_chapter_lines = sum(len(ch['event_targets']) for ch in chapters.values())
    report(f'Found {len(chapters)} chapters ({total_chapter_lines} lines) and {len(barks)} '
           f'bark characters ({total_bark_lines} lines) -- all loaded on demand', 100)
    return chapters, barks, media


def _parse_subtitle_entries(path):
    """One chapter's whole-mission subtitle .uasset -> its dialogue entries,
    text-only (no wems/audio -- load_chapter merges those in separately)."""
    entries = []
    for line_id, text in bdb.parse_subtitle_file(path):
        m = bdb.KEY_RE.match(line_id)
        if not m:
            continue
        _, num, character = m.group(1), int(m.group(2)), m.group(3)
        entries.append({
            'line_id': line_id, 'num': num, 'character': character, 'text': text,
            'wem_en': None, 'wem_en_subdir': None, 'wems': {},
        })
    entries.sort(key=lambda e: e['num'])
    return entries


def load_chapter(paks_dir, chapter, media, language, progress_cb=None, should_cancel=None):
    """Extract + parse everything for one chapter -- its one subtitle file
    (dialogue text) and its scripted event assets (the wem/audio mapping)
    -- and merge them into chapter['entries']. A chapter's target count is
    in the tens to low hundreds, not thousands, so this is fast even
    though it's the same one-subprocess-per-file extraction gather_script_db
    used to do for all 15,000+ targets across the whole game at once.
    `language` is whatever's currently selected in the UI -- see
    ensure_language for why only that one language's text gets fetched."""
    if chapter['loaded']:
        return

    def report(msg, percent=None):
        logger.info(msg)
        if progress_cb:
            progress_cb(msg, percent)

    tmp_root = os.path.join(CACHE_DIR, 'content')

    def _extract(item):
        cid, container, p = item
        out_path = os.path.join(tmp_root, _rel_from_content(p))
        if not os.path.isfile(out_path):
            if not pak_tools.get_chunk(paks_dir, cid, out_path, container=container):
                return None
        return out_path

    events = {}
    targets = chapter['event_targets']
    total = len(targets)
    report(f'Loading {chapter["code"]}...', 0)
    done = 0
    with ThreadPoolExecutor(max_workers=min(EXTRACT_WORKERS, max(1, total))) as pool:
        futures = [pool.submit(_extract, item) for item in targets]
        for fut in as_completed(futures):
            _check_cancel(should_cancel)
            out_path = fut.result()
            if out_path:
                line_id, info = bdb.index_event_file(out_path)
                if line_id:
                    events[line_id] = info
            done += 1
            report(f'  {done}/{total} events loaded', int(done / total * 70) if total else 70)

    entries = []
    if chapter['subtitle_target']:
        out_path = _extract(chapter['subtitle_target'])
        if out_path:
            entries = _parse_subtitle_entries(out_path)

    for e in entries:
        info = events.get(e['line_id'].lower())
        if info:
            en = info['wems'].get('English(US)')
            e['wems'] = info['wems']
            e['wem_en'] = en['file'] if en else None
            e['wem_en_subdir'] = en['subdir'] if en else None

    ensure_language(entries, paks_dir, media, language, progress_cb=progress_cb, should_cancel=should_cancel)
    chapter['entries'] = entries
    chapter['loaded'] = True
    report('Ready.', 100)


def load_bark_category(paks_dir, bucket, media, language, progress_cb=None, should_cancel=None):
    """Extract + parse one bark character/category's event assets. Unlike
    chapters, barks have no separate text pass -- everything (wems,
    character, category, num) comes out of this single extraction, same
    as gather_script_db used to do, just scoped to one category (tens to
    a couple hundred files) instead of all ~14,339 bark lines at once."""
    if bucket['entries'] is not None:
        return

    def report(msg, percent=None):
        logger.info(msg)
        if progress_cb:
            progress_cb(msg, percent)

    tmp_root = os.path.join(CACHE_DIR, 'content')
    targets = bucket['targets']

    def _extract_and_index(item):
        cid, container, p = item
        out_path = os.path.join(tmp_root, _rel_from_content(p))
        if not os.path.isfile(out_path):
            if not pak_tools.get_chunk(paks_dir, cid, out_path, container=container):
                return None, None, None
        return bdb.index_systemic_bark_file(out_path)

    entries = []
    total = len(targets)
    report(f'Loading {total} bark lines...', 0)
    done = 0
    with ThreadPoolExecutor(max_workers=min(EXTRACT_WORKERS, max(1, total))) as pool:
        futures = [pool.submit(_extract_and_index, item) for item in targets]
        for fut in as_completed(futures):
            _check_cancel(should_cancel)
            _character, _category, entry = fut.result()
            if entry:
                entries.append(entry)
            done += 1
            report(f'  {done}/{total} bark lines loaded', int(done / total * 80) if total else 80)

    entries.sort(key=lambda e: e['num'])
    ensure_language(entries, paks_dir, media, language, progress_cb=progress_cb, should_cancel=should_cancel)
    bucket['entries'] = entries
    report('Ready.', 100)


def _probe_paks(pak_paths, candidates, dest_path):
    """Try every (pak, candidate relative path) combination in parallel and
    extract straight to dest_path; returns the pak_path that produced it, or
    None. Only the one genuine match can succeed -- every other combo fails
    harmlessly (repak's `get` doesn't touch dest_path on failure) and fast
    (~40ms), so brute-forcing every classic pak beats maintaining any kind
    of index of which pak holds what."""
    def _try(item):
        pak_path, rel = item
        return pak_path if pak_tools.get_file(pak_path, rel, dest_path) else None

    attempts = [(pak_path, rel) for pak_path in pak_paths for rel in candidates]
    with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
        for result in pool.map(_try, attempts):
            if result:
                return result
    return None


def _candidate_wem_paths(language, subdir, wem_id):
    """The two places a line's wem can live: its own language's folder, or
    the generic pool that has no language folder at all (confirmed
    empirically for a handful of non-VO lines)."""
    suffix = f'{subdir}/{wem_id}.wem' if subdir else f'{wem_id}.wem'
    candidates = []
    if language:
        candidates.append(f'{MEDIA_PATH_PREFIX}/{language}/{suffix}')
    candidates.append(f'{MEDIA_PATH_PREFIX}/{suffix}')
    return candidates


def _extract_wem(media, language, subdir, wem_id, dest_wem):
    """Find + extract a line's .wem straight to dest_wem. Tries the pak
    already known to hold this language first (one repak call); falls back
    to probing every classic pak in parallel and remembers whichever pak
    answers for next time."""
    candidates = _candidate_wem_paths(language, subdir, wem_id)

    cached_pak = media['lang_pak_cache'].get(language)
    if cached_pak:
        for rel in candidates:
            if pak_tools.get_file(cached_pak, rel, dest_wem):
                return True

    pak_path = _probe_paks(media['pak_paths'], candidates, dest_wem)
    if pak_path:
        media['lang_pak_cache'][language] = pak_path
        return True

    logger.warning(
        f'no wem found for id={wem_id} subdir={subdir} language={language!r} '
        f'(tried {len(media["pak_paths"]) * len(candidates)} (pak, path) combinations, '
        f'candidates: {candidates})'
    )
    return False


def apply_cached_language(entries, media, language):
    """Cheap, in-memory-only counterpart to ensure_language for when that
    language's locres table has already been fetched this session (by some
    other chapter/category) -- just applies it to these entries, no
    subprocess call needed. Safe to call unconditionally; entries that
    already have this language's text, or lines with no match, are
    no-ops."""
    text_by_key = media.get('locres_by_lang', {}).get(language)
    if not text_by_key:
        return
    for e in entries:
        if language in (e.get('subtitles') or {}):
            continue
        text = text_by_key.get(e['line_id'].lower())
        if text:
            e.setdefault('subtitles', {})[language] = text


def ensure_language(entries, paks_dir, media, language, progress_cb=None, should_cancel=None):
    """Populate entry['subtitles'][language] for a batch of entries, for
    just the one language actually being viewed -- most sessions only ever
    look at one, so unlike the old approach (fetching every language
    present in a chapter's wems on every load) this only ever pays for a
    language the user actually selected. SOURCE_LANGUAGE is skipped
    entirely: chapters already have it via entry['text'] straight from
    build_database's parse, and barks were never subtitled in the first
    place (confirmed empirically -- 0 matches across every language,
    every category, in testing) so there's nothing there to fetch either.
    Each language's locres is extracted+parsed once per session and cached
    in media['locres_by_lang'] (see apply_cached_language), since the same
    handful of languages come up across every chapter/bark category a user
    opens.

    Takes the same (progress_cb, should_cancel) shape as load_chapter/
    load_bark_category -- not just for consistency, but because it also
    gets run directly as a NodeLoadThread target (see
    MainWindow._load_language_for_view in campaign_extracted.pyw) which always
    calls its target with those two as keyword arguments."""
    if language == SOURCE_LANGUAGE:
        return
    _check_cancel(should_cancel)

    def report(msg, percent=None):
        logger.info(msg)
        if progress_cb:
            progress_cb(msg, percent)

    cache = media.setdefault('locres_by_lang', {})
    if language not in cache:
        report(f'Loading {language} subtitle text...', 50)
        cache[language] = _load_locres_text(paks_dir, media, language)

    apply_cached_language(entries, media, language)
    applied = sum(1 for e in entries if language in (e.get('subtitles') or {}))
    report(f'  {language}: {applied} lines matched', 90)


def _load_locres_text(paks_dir, media, language):
    """Extracts and parses one language's Subtitles.locres, then deletes
    the extracted file again -- only the parsed dict is worth keeping (in
    media['locres_by_lang'], see ensure_language), not the raw file
    sitting in ./_cache. Same "don't hoard files on disk" rule as
    resolve_wav; this only ever runs once per language per session
    regardless, since ensure_language checks that in-memory cache first."""
    culture = LOCRES_CULTURE_BY_LANGUAGE.get(language)
    if not culture:
        logger.warning(f'no locres culture code known for language {language!r} -- skipping its subtitle text')
        return {}

    dest = os.path.join(CACHE_DIR, 'locres', f'{culture}.locres')
    rel = f'{LOCRES_PATH_PREFIX}/{culture}/Subtitles.locres'
    if not _probe_paks(media['pak_paths'], [rel], dest):
        logger.warning(f'no Subtitles.locres found for language={language!r} culture={culture!r}')
        return {}

    try:
        return locres.parse_flat(open(dest, 'rb').read())
    except Exception:
        logger.exception(f'failed to parse Subtitles.locres for language={language!r}')
        return {}
    finally:
        try:
            os.remove(dest)
        except OSError:
            pass


def resolve_wav(media, language, subdir, wem_id):
    """Extract + convert one line's audio fresh every time it's requested --
    returns a local .wav path or None. Deliberately not cached across plays:
    extraction+conversion is fast enough (a couple retoc/vgmstream calls,
    well under a second) that caching just accumulates .wav/.wem files on
    disk nobody asked to keep. The caller (MainWindow in campaign_extracted.pyw)
    deletes each line's files again once playback moves on, so at most the
    currently-playing line's pair ever sits in ./_cache/audio."""
    if not media or not media['pak_paths']:
        logger.warning('resolve_wav called but no media pak is available')
        return None

    tmp_wem = os.path.join(CACHE_DIR, 'audio', f'{wem_id}.wem')
    tmp_wav = os.path.join(CACHE_DIR, 'audio', f'{wem_id}.wav')
    if not _extract_wem(media, language, subdir, wem_id, tmp_wem):
        return None

    if not pak_tools.convert_to_wav(tmp_wem, tmp_wav):
        logger.warning(f'vgmstream conversion failed for {tmp_wem}')
        return None
    return tmp_wav


def export_wav(media, language, subdir, wem_id, dest_path):
    """Extract + convert straight to a user-chosen destination path."""
    if not media or not media['pak_paths']:
        logger.warning('export_wav called but no media pak is available')
        return False

    tmp_wem = os.path.join(CACHE_DIR, 'audio', f'{wem_id}.wem')
    if not os.path.isfile(tmp_wem):
        if not _extract_wem(media, language, subdir, wem_id, tmp_wem):
            return False
    ok = pak_tools.convert_to_wav(tmp_wem, dest_path)
    if not ok:
        logger.warning(f'vgmstream conversion failed for {tmp_wem} -> {dest_path}')
    return ok
