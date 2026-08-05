"""Shared logging setup. app.log lives next to the scripts (survives app
close, overwritten fresh each run) so problems can be diagnosed after the
fact without digging through a temp folder. _cache (per-run scratch data:
extracted uassets, extracted/converted audio) is deleted on clean app exit
-- see content_source.cleanup_cache()."""
import logging
import os
import sys

# Under PyInstaller, __file__ resolves inside the bundled _internal folder,
# not next to the .exe -- sys.frozen + sys.executable is PyInstaller's own
# documented way to find the real install directory in that case.
if getattr(sys, 'frozen', False):
    SCRIPT_DIR = os.path.dirname(sys.executable)
else:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(SCRIPT_DIR, '_cache')
LOG_PATH = os.path.join(SCRIPT_DIR, 'app.log')
CONFIG_PATH = os.path.join(SCRIPT_DIR, 'config.json')

os.makedirs(CACHE_DIR, exist_ok=True)

logger = logging.getLogger('hac')
logger.setLevel(logging.DEBUG)
if not logger.handlers:
    _h = logging.FileHandler(LOG_PATH, mode='w', encoding='utf-8')
    _h.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S'))
    logger.addHandler(_h)
