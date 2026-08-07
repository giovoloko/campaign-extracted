# Campaign Extracted

A small vibecoded Windows desktop app for browsing the mission dialogue/script
of *Halo: Campaign Evolved* straight out of the game's `.pak` files, and
playing or exporting the matching voice-over line as a `.wav`.

<img width="1467" height="937" alt="Screenshot 2026-08-05 195915" src="https://github.com/user-attachments/assets/c759168c-d3ba-4cfd-8c57-6730d93d6547" />

It reads the game's files directly and writes nothing back to them --
read-only, for personal/offline use against files you already own.

At the moment I've only tried this with the *Steam* version of the game as that's the one I own. Would probably need extra work for the *Microsoft Store* version to work.

## Dependencies

This app doesn't do any of the actual pak/audio work itself -- it shells out
to three open-source tools, downloaded and SHA256-verified on first launch
(never committed to this repo):

- [retoc](https://github.com/trumank/retoc) -- reads the game's IoStore
  containers to find dialogue/event assets
- [repak](https://github.com/trumank/repak) -- reads the classic `.pak`
  files that hold the actual voice-over audio
- [vgmstream](https://github.com/vgmstream/vgmstream) -- converts the
  extracted `.wem` audio to `.wav`

All three are MIT/Apache/ISC-licensed and fine to redistribute.

## Download

Find the latest build on the [Releases page](../../releases). You can also
download the "Source code" zip under the same release if you'd rather run
the non-packaged Python version.

## More

See the [Wiki](../../wiki) for how the extraction pipeline works, the
project layout, known limitations, and running from source.
