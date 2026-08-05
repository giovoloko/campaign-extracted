# Changelog

## v1.0.1

- Fixed a first-launch bug where a random handful of dialogue lines could
  come up "not in this language" even when that language's audio existed --
  a chapter's first load fires off a big burst of extraction requests at
  once, and on a cold start a few of those could transiently fail. They now
  retry automatically instead of silently giving up.
- Reworked the README to focus on what you need to download and run the
  app; the technical write-up (how the extraction pipeline works, project
  layout, known limitations) and the from-source instructions moved to the
  [Wiki](../../wiki).

## v1.0.0

- First public release.
- Browse Halo: Campaign Evolved's mission dialogue by chapter, plus character
  "barks" (idle/pain/exclaim lines), with per-line play/export to `.wav`.
- Switch between every language the game ships and see translated subtitle
  text alongside the audio.
- retoc, repak, and vgmstream are downloaded and SHA256-verified from their
  official GitHub releases the first time the app runs, instead of being
  bundled in the repo -- keeps the download small and means nothing here
  redistributes RAD Game Tools' proprietary Oodle library (which, it turns
  out, this game's files don't even need).
- Ships as both a standalone Windows `.exe` and a Python source download.
