"""Downloads and verifies the third-party CLI tools this app shells out to
(retoc, repak, vgmstream-cli) on first launch, instead of vendoring them in
the repo. Each is pinned to an exact upstream release + its SHA256 -- see
TOOLS below -- so a tampered or corrupted download is refused rather than
extracted. Every run after the first is a no-op, since ensure_tools() only
touches tools that aren't already present.

Layout matches what pak_tools.py has always expected:
    tools/retoc/retoc.exe
    tools/repak/repak.exe
    tools/vgmstream/vgmstream-cli.exe
"""
import hashlib
import io
import os
import urllib.request
import zipfile

from applog import logger, SCRIPT_DIR

TOOLS_DIR = os.path.join(SCRIPT_DIR, 'tools')

TOOLS = [
    {
        'name': 'retoc',
        'version': 'v0.1.5',
        'url': 'https://github.com/trumank/retoc/releases/download/v0.1.5/retoc_cli-x86_64-pc-windows-msvc.zip',
        'sha256': 'cc036b06ad3bdcf7003690b00d82719980c374e48a95bf0654f9959148d263aa',
        'exe': 'retoc.exe',
    },
    {
        'name': 'repak',
        'version': 'v0.2.3',
        'url': 'https://github.com/trumank/repak/releases/download/v0.2.3/repak_cli-x86_64-pc-windows-msvc.zip',
        'sha256': '6720d602144d75df477a99d5bedb6ea780997546afc335901d4937cafeaa73fa',
        'exe': 'repak.exe',
    },
    {
        'name': 'vgmstream',
        'version': 'r2117',
        'url': 'https://github.com/vgmstream/vgmstream/releases/download/r2117/vgmstream-win64.zip',
        'sha256': '6c4a8a3813864fefed081bbd337dbc0ad93bf88e0b92f5db98d7ab258b22dc6c',
        'exe': 'vgmstream-cli.exe',
    },
]


class ToolFetchError(RuntimeError):
    pass


def missing_tools():
    return [t for t in TOOLS if not os.path.isfile(os.path.join(TOOLS_DIR, t['name'], t['exe']))]


def ensure_tools(progress_cb=None):
    """Downloads+verifies+extracts any of TOOLS not already present under
    tools/. progress_cb(tool_name, index, total), if given, is called right
    before each download starts. Raises ToolFetchError on network failure
    or a checksum mismatch -- never extracts/runs an unverified download."""
    missing = missing_tools()
    if not missing:
        return
    logger.info(f'fetching {len(missing)} missing tool(s): {[t["name"] for t in missing]}')
    for i, tool in enumerate(missing):
        if progress_cb:
            progress_cb(tool['name'], i, len(missing))
        _fetch_one(tool)


def _fetch_one(tool):
    logger.info(f'downloading {tool["name"]} {tool["version"]} from {tool["url"]}')
    try:
        with urllib.request.urlopen(tool['url'], timeout=60) as resp:
            data = resp.read()
    except Exception as e:
        raise ToolFetchError(
            f'Failed to download {tool["name"]} ({tool["version"]}):\n{e}\n\n'
            f'URL: {tool["url"]}'
        ) from e

    digest = hashlib.sha256(data).hexdigest()
    if digest != tool['sha256']:
        raise ToolFetchError(
            f'{tool["name"]} download failed checksum verification '
            f'(expected {tool["sha256"]}, got {digest}). Refusing to '
            f'extract or run it. Try again -- if this keeps happening, '
            f'the upstream release may have changed and TOOLS in '
            f'tool_fetch.py needs updating.'
        )

    dest_dir = os.path.join(TOOLS_DIR, tool['name'])
    os.makedirs(dest_dir, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        zf.extractall(dest_dir)
    logger.info(f'{tool["name"]} verified and extracted to {dest_dir}')

    exe_path = os.path.join(dest_dir, tool['exe'])
    if not os.path.isfile(exe_path):
        raise ToolFetchError(
            f'{tool["name"]} archive extracted but {tool["exe"]} was not '
            f'found inside it -- the upstream release layout may have '
            f'changed.'
        )
