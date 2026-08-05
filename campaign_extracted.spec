# PyInstaller spec for Campaign Extracted.
#
# Bundles only the app itself (this file + the other .py modules it imports)
# and PySide6 -- NOT tools/, which tool_fetch.py downloads and verifies on
# first launch instead (see its module docstring). Keeps the built exe small
# and means there's never a second, possibly-stale copy of retoc/repak/
# vgmstream to keep in sync with the source-run path.
#
# Build:  pyinstaller campaign_extracted.spec

a = Analysis(
    ['campaign_extracted.pyw'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='CampaignExtracted',
    console=False,
    onefile=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name='CampaignExtracted',
)
