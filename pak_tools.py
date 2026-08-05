"""
Subprocess wrappers around the three external CLIs this app shells out to:
  - retoc         (github.com/trumank/retoc) reads Unreal IoStore .pak/.utoc/.ucas
  - repak         (github.com/trumank/repak) reads classic Unreal .pak archives directly
  - vgmstream-cli (vgmstream project) converts Wwise .wem -> .wav

Assumed layout, all resolved relative to this file's own folder (not the
current working directory -- double-clicking a script on Windows can leave
cwd somewhere unexpected, so anchoring to __file__ avoids a whole class of
"works from terminal, not by double click" bugs):
    tools/retoc/retoc.exe
    tools/repak/repak.exe
    tools/vgmstream/vgmstream-cli.exe
"""
import os
import re
import glob
import subprocess
import time

from applog import logger, SCRIPT_DIR

RETOC_EXE = os.path.join(SCRIPT_DIR, 'tools', 'retoc', 'retoc.exe')
REPAK_EXE = os.path.join(SCRIPT_DIR, 'tools', 'repak', 'repak.exe')
VGMSTREAM_EXE = os.path.join(SCRIPT_DIR, 'tools', 'vgmstream', 'vgmstream-cli.exe')

# Prevent a console window from flashing open for every single subprocess
# call on Windows (there's no equivalent needed on other platforms).
_NO_WINDOW_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0


def _run(exe, args, log_full_on_fail=True):
    if not os.path.isfile(exe):
        logger.error(f'executable not found: {exe}')
    result = subprocess.run([exe] + args, capture_output=True, text=True,
                             creationflags=_NO_WINDOW_FLAGS)
    if result.returncode != 0 and log_full_on_fail:
        logger.debug(
            f'CMD FAILED (exit {result.returncode}): {exe} {" ".join(args)}\n'
            f'  stdout: {result.stdout[:800]!r}\n'
            f'  stderr: {result.stderr[:800]!r}'
        )
    return result


# ---------------------------------------------------------------- retoc ---

# Real `retoc list --path` output is a 4-column table:
#   <container_name>          <chunk_id: 24 hex chars>   <chunk_type>   <path or '-'>
# e.g.:
#   pakchunk0-Windows         9862a94817ccff2100000001   ExportBundleData   ../../../Meteorite/Content/WwiseAudio/Events/scripted/.../Play_X.uasset
#   global                    000000000000000000000005   ScriptObjects      -
LIST_LINE_RE = re.compile(r'^(\S+)\s+([0-9a-fA-F]{24})\s+(\S+)\s+(.*)$')


def _parse_list_output(stdout):
    """Parse `retoc list --path` output into (chunk_id, container, path)
    triples, one per line that actually has a real path (skips
    ContainerHeader/ScriptObjects entries, which show '-' instead of a
    path). container is kept so get_chunk() can target that one .utoc file
    directly instead of the whole Paks folder."""
    entries = []
    for line in stdout.splitlines():
        line = line.rstrip()
        if not line:
            continue
        m = LIST_LINE_RE.match(line)
        if not m:
            continue
        container, chunk_id, _chunk_type, path = m.groups()
        if path == '-':
            continue
        entries.append((chunk_id, container, path))
    return entries


_utoc_cache = {}


def _container_to_utoc(paks_dir, container):
    """Resolve a container name (e.g. 'pakchunk0-Windows') to its actual
    .utoc file, so get_chunk() can point at just that one archive instead
    of the whole Paks folder -- passing the whole folder likely forces
    retoc to open/index every container in it just to find which one holds
    the requested chunk, on every single call. Cached per paks_dir since
    this folder doesn't change during a run."""
    if paks_dir not in _utoc_cache:
        mapping = {}
        for f in glob.glob(os.path.join(paks_dir, '**', '*.utoc'), recursive=True):
            stem = os.path.splitext(os.path.basename(f))[0]
            mapping[stem] = f
        _utoc_cache[paks_dir] = mapping
        logger.info(f'indexed {len(mapping)} .utoc files under {paks_dir}')
    return _utoc_cache[paks_dir].get(container)


def list_paths(paks_dir):
    """Return [(chunk_id, container, virtual_path), ...] for every asset in the pak set."""
    logger.info(f'retoc list against: {paks_dir}')
    result = _run(RETOC_EXE, ['list', paks_dir, '--path'])
    used_fallback = False
    if not (result.returncode == 0 and result.stdout.strip()):
        used_fallback = True
        logger.info('retoc list on the folder directly failed/empty, trying per-.utoc fallback')
        raw_lines = []
        for utoc in glob.glob(os.path.join(paks_dir, '*.utoc')):
            r = _run(RETOC_EXE, ['list', utoc, '--path'])
            if r.returncode == 0:
                raw_lines.extend(r.stdout.splitlines())
        stdout = '\n'.join(raw_lines)
    else:
        stdout = result.stdout

    sample = stdout.splitlines()[:15]
    logger.debug('sample of retoc list output (first 15 lines):\n' + '\n'.join(sample))

    entries = _parse_list_output(stdout)
    logger.info(f'retoc list: {len(entries)} entries parsed (fallback used: {used_fallback})')
    if not entries:
        raise RuntimeError(
            'retoc list produced no output. See app.log for the raw command(s) '
            'run; try `retoc list Paks --path` manually and check RETOC_EXE '
            f'({RETOC_EXE}) points at the right binary.'
        )
    return entries


GET_CHUNK_RETRIES = 3   # total attempts, not extra retries -- see get_chunk
GET_CHUNK_RETRY_DELAY = 0.25   # seconds, between attempts


def get_chunk(paks_dir, chunk_id, out_path, container=None):
    """Extract a single chunk (by the id returned from list_paths) to out_path.
    If container is given, resolves it to that specific .utoc file so retoc
    doesn't have to check every container in paks_dir to find this chunk.

    Retries a few times on failure: a chapter load fires up to EXTRACT_WORKERS
    (content_source.py) retoc processes at once, all reading the same
    container -- on a cold OS file cache (first chapter loaded in a fresh
    process) that concurrent burst can transiently fail for a handful of
    chunks even though the chunk is genuinely there, which a moment's retry
    clears up (see get_chunk failed: ... log lines that succeed on retry)."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    target = paks_dir
    if container:
        resolved = _container_to_utoc(paks_dir, container)
        if resolved:
            target = resolved

    for attempt in range(1, GET_CHUNK_RETRIES + 1):
        result = _run(RETOC_EXE, ['get', target, str(chunk_id), out_path], log_full_on_fail=False)
        ok = result.returncode == 0 and os.path.isfile(out_path)
        if ok:
            if attempt > 1:
                logger.info(f'get_chunk succeeded on retry {attempt} for id={chunk_id}')
            return True

        logger.debug(
            f'get_chunk failed (attempt {attempt}/{GET_CHUNK_RETRIES}): id={chunk_id} '
            f'container={container} target={target} out={out_path}\n'
            f'  stderr: {result.stderr[:400]!r}'
        )
        # retoc writes straight to out_path, so a non-zero exit can still
        # leave a truncated file behind. Callers check os.path.isfile(out_path)
        # to skip re-extracting on the next load -- leaving a partial file
        # here would make that failure permanent instead of retried.
        if os.path.isfile(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        if attempt < GET_CHUNK_RETRIES:
            time.sleep(GET_CHUNK_RETRY_DELAY)

    return False


# ---------------------------------------------------------------- repak ---

def get_file(pak_path, file_path, out_path):
    """Extract a single file (by its exact pak-relative path, e.g.
    'Meteorite/Content/WwiseAudio/Media/German/86/869237271.wem') straight
    to out_path. No prior listing needed -- repak looks the path up in the
    pak's own index and fails fast (~40ms) if it's not there, which is what
    content_source.py leans on to probe classic paks directly."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    result = subprocess.run([REPAK_EXE, 'get', pak_path, file_path],
                             capture_output=True, creationflags=_NO_WINDOW_FLAGS)
    if result.returncode != 0:
        logger.debug(
            f'repak get failed: pak={pak_path} file={file_path}\n'
            f'  stderr: {result.stderr[:400]!r}'
        )
        return False
    if not result.stdout:
        logger.debug(f'repak get returned empty output for file={file_path}')
        return False
    with open(out_path, 'wb') as f:
        f.write(result.stdout)
    return os.path.isfile(out_path) and os.path.getsize(out_path) > 0


# ------------------------------------------------------------ vgmstream ---

def convert_to_wav(src_wem, dst_wav):
    os.makedirs(os.path.dirname(dst_wav), exist_ok=True)
    result = _run(VGMSTREAM_EXE, ['-o', dst_wav, src_wem])
    return result.returncode == 0 and os.path.isfile(dst_wav)
