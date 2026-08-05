import os, re, struct

from applog import logger

KEY_RE = re.compile(r'^VO_SCR_([A-Z0-9]+)_(\d+)_(\w+)$', re.IGNORECASE)
WEM_RE = re.compile(rb'Media/([A-Za-z()]+)/(\d+)/(\d+\.wem)')
CHAPTER_DIR_RE = re.compile(r'^(m\d+)(.*)$', re.IGNORECASE)

# Systemic barks (idle/exclaim/pain/etc.) aren't scripted dialogue -- they
# live under WwiseAudio/Events/Systemic instead of .../Scripted, are never
# referenced by any Subtitles .uasset, and aren't tied to one mission (a
# character's bark pool is shared across every level they appear in -- see
# index_systemic_barks). '.+' is greedy so it eats as much of the middle as
# possible, which naturally leaves the *last* '_<digits>_<word>' at the end
# for the id/character groups even though the category itself often
# contains its own digits (e.g. "default_08idle_idle").
SYS_KEY_RE = re.compile(r'^VO_SYS_(.+)_(\d+)_(\w+)$', re.IGNORECASE)

# Row names out of Meteorite/Content/UI/Data/DT_MissionRichPresence.uasset,
# e.g. b'A15', b'B30', b'E30' -- see parse_mission_rich_presence_codes.
# Confirmed empirically against the live asset: this exact shape (one
# letter A-E, two digits) appears nowhere else in that file, so a plain
# regex over the raw bytes is reliable without a full DataTable parser.
MISSION_CODE_RE = re.compile(rb'[A-E][0-9]{2}')

def parse_mission_rich_presence_codes(data):
    """DT_MissionRichPresence.uasset's row names, in table order, e.g.
    ['A15', 'A30', 'A50', 'B30', ..., 'E30']. There are exactly 13 -- one
    per real chapter (M01-M10, M12-M14; there's no M11) -- in campaign
    order, confirmed against the actual mission list. Zipped against the
    chapters sorted the same way, each code is then the key into
    Game.locres for that chapter's real, officially localized name (see
    content_source._assign_chapter_names) -- no hardcoded name list
    needed. Order is preserved and de-duplicated since the asset's raw
    bytes could in principle repeat a token; measured behavior is exactly
    one hit per code with no repeats."""
    seen = []
    for m in MISSION_CODE_RE.finditer(data):
        code = m.group().decode()
        if code not in seen:
            seen.append(code)
    return seen

# Fallback only -- used by the standalone build() below (a manual/debug
# entry point the live app no longer calls; see content_source.py's
# list_and_bucket/_assign_chapter_names for the app's actual chapter-naming
# path, which pulls real names straight from the game's own data instead).
MISSION_NAMES = {
    'M01': 'Pillar of Autumn', 'M02': 'Halo', 'M03': 'Truth and Reconciliation',
    'M04': 'The Silent Cartographer', 'M05': 'Assault on the Control Room',
    'M06': '343 Guilty Spark', 'M07': 'The Library', 'M08': 'Two Betrayals',
    'M09': 'Keyes', 'M10': 'The Maw',
}

def humanize(suffix):
    m = re.match(r'dlc(\d+)$', suffix, re.IGNORECASE)
    if m:
        return f'DLC {m.group(1)}'
    return suffix.capitalize() if suffix else ''

def chapter_labels_from_folders(events_root):
    labels = {}
    if not os.path.isdir(events_root):
        return labels
    for entry in os.listdir(events_root):
        if not os.path.isdir(os.path.join(events_root, entry)):
            continue
        m = CHAPTER_DIR_RE.match(entry)
        if m:
            labels[m.group(1).upper()] = m.group(2)
    return labels

def chapter_code_and_suffix(label):
    """('VO_SCR_M14DLC3' or 'M14DLC3' or 'vo_scr_m01pillarofautumn') ->
    ('M14', 'DLC3') / ('M01', 'pillarofautumn'). Works directly off a
    virtual pak path's folder/file name -- no extraction needed -- so
    callers can bucket targets by chapter before pulling any bytes. Returns
    (None, None) if the label doesn't look chapter-coded at all."""
    s = re.sub(r'^vo_scr_', '', label, flags=re.IGNORECASE)
    m = CHAPTER_DIR_RE.match(s)
    if not m:
        return None, None
    return m.group(1).upper(), m.group(2)

def read_fstrings(data):
    out = []
    i, n = 0, len(data)
    while i < n - 4:
        (length,) = struct.unpack_from('<i', data, i)
        if length == 0:
            i += 1; continue
        if 0 < length < 300:
            start, end = i + 4, i + 4 + length
            if end <= n and data[end-1] == 0:
                chunk = data[start:end-1]
                if chunk and all(32 <= b < 127 for b in chunk):
                    out.append(chunk.decode('ascii')); i = end; continue
        elif -300 < length < 0:
            ulen = -length
            start, end = i + 4, i + 4 + ulen*2
            if end <= n and data[end-2:end] == b'\x00\x00':
                chunk = data[start:end-2]
                try:
                    s = chunk.decode('utf-16-le')
                    if s and all(32 <= ord(c) < 0x2500 for c in s):
                        out.append(s); i = end; continue
                except Exception:
                    pass
        i += 1
    return out

def parse_subtitle_file(path):
    strings = read_fstrings(open(path, 'rb').read())
    lines = []
    i = 0
    while i < len(strings):
        s = strings[i]
        if KEY_RE.match(s):
            nxt = strings[i+1] if i+1 < len(strings) else None
            if nxt and KEY_RE.match(nxt):
                lines.append((s, ''))
                i += 1
            else:
                lines.append((s, nxt or ''))
                i += 2
        else:
            i += 1
    return lines

def index_event_file(full_path):
    """Parse one already-extracted Play_*.uasset event wrapper for its wem
    mapping. Returns (line_id_lower, {'wems': {...}, 'file': full_path}),
    or (None, None) if the filename doesn't look like a scripted event --
    the single-file building block both index_events (full-tree) and the
    lazy per-chapter loader in content_source.py use."""
    fn = os.path.basename(full_path)
    if not fn.lower().endswith('.uasset') or not fn.lower().startswith('play_'):
        return None, None
    line_id = fn[5:-7]  # strip 'Play_' and '.uasset'
    data = open(full_path, 'rb').read()
    wems = {lang.decode(): {'file': wem.decode(), 'subdir': sub.decode()}
            for lang, sub, wem in WEM_RE.findall(data)}
    return line_id.lower(), {'wems': wems, 'file': full_path}

def humanize_bark_category(raw):
    """'default_08idle_idle' -> 'Idle'; 'default_11involuntary_pain' ->
    'Involuntary Pain'. Strips the 'default_'/leading-digit noise that's
    just Wwise container bookkeeping and collapses accidental word repeats
    (idle_idle), since none of that is meaningful to show in the UI."""
    s = re.sub(r'^default_', '', raw, flags=re.IGNORECASE)
    s = re.sub(r'^\d+_?', '', s)
    words = [w for w in s.split('_') if w]
    deduped = []
    for w in words:
        if not deduped or deduped[-1].lower() != w.lower():
            deduped.append(w)
    return ' '.join(w.capitalize() for w in deduped) or raw

def bark_identity_from_filename(fn):
    """('Play_VO_SYS_default_11involuntary_pain_bisenti_00020_Bisenti.uasset')
    -> ('Bisenti', 'Involuntary Pain', num). Pure filename regex, no file
    content involved -- this is what lets bark targets be bucketed by
    character/category straight from a `retoc list` result, before
    anything is extracted. Returns (None, None, None) if fn doesn't match
    the expected systemic-bark naming."""
    if not fn.lower().endswith('.uasset') or not fn.lower().startswith('play_'):
        return None, None, None
    event_name = fn[5:-7]  # strip 'Play_' and '.uasset'
    m = SYS_KEY_RE.match(event_name)
    if not m:
        return None, None, None
    category_raw, num, character = m.groups()
    return character, humanize_bark_category(category_raw), int(num)

def index_systemic_bark_file(full_path):
    """Parse one already-extracted systemic-bark Play_*.uasset. Returns
    (character, category_label, entry), or (None, None, None) if the
    filename doesn't match -- the single-file building block both
    index_systemic_barks (full-tree) and the lazy per-category loader in
    content_source.py use."""
    fn = os.path.basename(full_path)
    character, category, num = bark_identity_from_filename(fn)
    if character is None:
        return None, None, None
    event_name = fn[5:-7]
    data = open(full_path, 'rb').read()
    wems = {lang.decode(): {'file': wem.decode(), 'subdir': sub.decode()}
            for lang, sub, wem in WEM_RE.findall(data)}
    en = wems.get('English(US)')
    entry = {
        'line_id': event_name,
        'num': num,
        'character': character,
        'text': '',
        'wem_en': en['file'] if en else None,
        'wem_en_subdir': en['subdir'] if en else None,
        'wems': wems,
        'category': category,
    }
    return character, category, entry

def index_systemic_barks(systemic_root):
    """character -> category label -> [entries], for non-dialogue Wwise
    barks that live entirely outside the Scripted subtitle pipeline (see
    SYS_KEY_RE above). Grouped by character rather than by chapter: the
    Play_*.uasset event wrappers carry no level/mission metadata at all,
    and Guilty Spark's bark folder (for example) is a single pool shared
    across every mission he appears in, not one per mission."""
    barks = {}
    if not os.path.isdir(systemic_root):
        return barks
    for dirpath, _, filenames in os.walk(systemic_root):
        for fn in filenames:
            character, category, entry = index_systemic_bark_file(os.path.join(dirpath, fn))
            if character:
                barks.setdefault(character, {}).setdefault(category, []).append(entry)
    for cats in barks.values():
        for entries in cats.values():
            entries.sort(key=lambda e: e['num'])
    return barks
