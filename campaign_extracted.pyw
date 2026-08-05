"""
Campaign Extracted — desktop app.

Assumed layout, all resolved relative to this script's own folder:
    campaign_extracted.pyw
    content_source.py, pak_tools.py, build_database.py, applog.py
    tools/retoc/retoc.exe
    tools/repak/repak.exe
    tools/vgmstream/vgmstream-cli.exe

The game's Paks folder is *not* expected next to the script -- its location
(actually the game's install root; see resolve_paks_dir()) is picked once
via a folder dialog and remembered in config.json (next to this script) so
later launches skip straight to loading. Use the "Change Game Folder..."
button to point at a different install.

The pak set is re-listed fresh every launch (fast, a couple seconds) and
nothing is extracted up front at all -- the nav tree's chapter/bark names
and counts come straight out of path/filename text (see
content_source.list_and_bucket). A chapter or bark category's actual
dialogue text and audio mapping are only extracted the first time it's
clicked in the nav tree (load_chapter / load_bark_category), since retoc/
repak have no batch-extract option and pulling all ~15k targets eagerly
used to take minutes. Search is scoped to whatever's currently selected,
for the same reason -- nothing gets pulled to disk that wasn't asked for.
Audio media lives in classic .pak siblings that aren't reachable through
the game's normal IoStore containers -- it's read directly with repak
instead (see content_source.py), no conversion step needed. Per-run
scratch data goes in ./_cache (deleted on clean exit, and any retoc/repak
child process still running gets killed by the OS the instant this process
dies by any means -- see win_job.py). app.log sits next to the scripts and
persists across runs.

Run:  python campaign_extracted.pyw
"""
import os
import sys
import re
import json

from PySide6.QtCore import Qt, QUrl, QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QTreeWidget, QTreeWidgetItem, QLineEdit, QLabel, QPushButton,
    QScrollArea, QFrame, QFileDialog, QMessageBox, QProgressDialog,
    QSplitter, QSizePolicy, QComboBox, QSlider, QProgressBar,
)
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput

import content_source as csrc
import tool_fetch
import win_job
from applog import logger, SCRIPT_DIR, LOG_PATH, CONFIG_PATH

# Path from the game's install root down to its Paks folder -- fixed for
# this game (Halo: Campaign Evolved's Unreal project is named Meteorite).
GAME_PAKS_SUBPATH = os.path.join('Meteorite', 'Content', 'Paks')
DEFAULT_LANGUAGE = 'English(US)'
CHAPTER_NUM_RE = re.compile(r'(\d+)')


def chapter_sort_key(code):
    m = CHAPTER_NUM_RE.search(code)
    return int(m.group(1)) if m else 999


def _fmt_ms(ms):
    total_seconds = max(0, ms) // 1000
    return f'{total_seconds // 60}:{total_seconds % 60:02d}'


def resolve_paks_dir(root):
    """root is the folder the user picked -- either the game's install root
    (containing Meteorite/Content/Paks) or the Paks folder itself (kept for
    anyone pointing straight at it out of habit). Returns the actual Paks
    folder, or None if neither pans out."""
    if not root or not os.path.isdir(root):
        return None
    candidate = os.path.join(root, GAME_PAKS_SUBPATH)
    if os.path.isdir(candidate):
        return candidate
    if any(f.lower().endswith(('.pak', '.utoc')) for f in os.listdir(root)):
        return root
    return None


def load_config():
    try:
        with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(config):
    try:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2)
    except OSError:
        logger.exception(f'failed to write {CONFIG_PATH}')


def prompt_for_game_root(parent):
    """Loops until the user either picks a folder that resolves to a Paks
    folder, or gives up. Returns the picked root (not the resolved Paks
    path -- that's what gets remembered in config.json)."""
    while True:
        chosen = QFileDialog.getExistingDirectory(
            parent, "Select the game's install folder (the one containing Meteorite\\Content\\Paks)")
        if not chosen:
            return None
        if resolve_paks_dir(chosen):
            return chosen
        retry = QMessageBox.question(
            parent, 'Paks not found',
            f"Couldn't find {GAME_PAKS_SUBPATH} under that folder, and it "
            "doesn't look like a Paks folder itself.\n\nTry a different folder?",
            QMessageBox.Yes | QMessageBox.No)
        if retry != QMessageBox.Yes:
            return None


class ListThread(QThread):
    """Fast startup pass: lists the pak set and buckets chapters/barks by
    path/filename alone, plus the ~13 chapter subtitle files (see
    content_source.list_and_bucket) -- seconds, not minutes."""
    progress = Signal(str, int)   # message, overall percent (0-100)
    done = Signal(dict, dict, dict)   # chapters, barks, media
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, paks_dir):
        super().__init__()
        self.paks_dir = paks_dir

    def run(self):
        try:
            chapters, barks, media = csrc.list_and_bucket(
                self.paks_dir, progress_cb=self.progress.emit,
                should_cancel=self.isInterruptionRequested)
            self.done.emit(chapters, barks, media)
        except csrc.Cancelled:
            self.cancelled.emit()
        except Exception as e:
            logger.exception('list_and_bucket crashed')
            self.failed.emit(str(e))


class NodeLoadThread(QThread):
    """Runs content_source.load_chapter or load_bark_category for
    whichever chapter/bark category the user just clicked -- a few dozen to
    a few hundred files, not the whole pak set."""
    progress = Signal(str, int)
    done = Signal()
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, fn, *args):
        super().__init__()
        self.fn = fn
        self.args = args

    def run(self):
        try:
            self.fn(*self.args, progress_cb=self.progress.emit,
                    should_cancel=self.isInterruptionRequested)
            self.done.emit()
        except csrc.Cancelled:
            self.cancelled.emit()
        except Exception as e:
            logger.exception('node load crashed')
            self.failed.emit(str(e))


class AudioThread(QThread):
    ready = Signal(str, str)   # wem_id, wav_path (empty on failure)

    def __init__(self, media, language, subdir, wem_id):
        super().__init__()
        self.media = media
        self.language = language
        self.subdir = subdir
        self.wem_id = wem_id

    def run(self):
        try:
            wav = csrc.resolve_wav(self.media, self.language, self.subdir, self.wem_id)
        except Exception:
            logger.exception(f'AudioThread crashed resolving wem_id={self.wem_id}')
            wav = None
        self.ready.emit(self.wem_id, wav or '')


def _selectable_label(text, object_name=None):
    label = QLabel(text)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
    label.setCursor(Qt.IBeamCursor)
    if object_name:
        label.setObjectName(object_name)
    return label


class LineRow(QFrame):
    def __init__(self, entry, window):
        super().__init__()
        self.entry = entry
        self.window = window
        self.setObjectName('lineRow')

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 8, 14, 8)
        layout.setSpacing(12)

        num = _selectable_label(f"{entry['num']:05d}", 'numLabel')
        num.setFixedWidth(50)
        layout.addWidget(num)

        char = _selectable_label(entry.get('character') or '')
        char.setFixedWidth(80)
        layout.addWidget(char)

        text = self._current_text()
        text_label = _selectable_label(text or '(no subtitle text)', 'textLabel' if text else 'emptyText')
        text_label.setWordWrap(True)
        text_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        layout.addWidget(text_label, stretch=1)

        wems = entry.get('wems') or {}
        has_any = bool(wems)
        self.wem_label = _selectable_label('...' if has_any else 'no event found', 'wemLabel')
        self.wem_label.setFixedWidth(140)
        layout.addWidget(self.wem_label)

        if has_any:
            play_btn = QPushButton('▶')
            play_btn.setFixedWidth(32)
            play_btn.clicked.connect(self._on_play_clicked)
            layout.addWidget(play_btn)
            self.play_btn = play_btn
            self.is_playing = False

            save_btn = QPushButton('⭳')
            save_btn.setFixedWidth(32)
            save_btn.clicked.connect(self.save_audio)
            layout.addWidget(save_btn)

        self._refresh_wem_label()

    def _current_wem(self):
        lang = self.window.current_language()
        info = (self.entry.get('wems') or {}).get(lang)
        return info  # {'file': ..., 'subdir': ...} or None

    def _current_text(self):
        lang = self.window.current_language()
        subs = self.entry.get('subtitles') or {}
        return subs.get(lang) or self.entry.get('text') or ''

    def _refresh_wem_label(self):
        info = self._current_wem()
        self.wem_label.setText(info['file'] if info else 'not in this language')

    def _on_play_clicked(self):
        if self.is_playing:
            self.window.stop_playback()
        else:
            self.play_audio()

    def play_audio(self):
        info = self._current_wem()
        if not info:
            return
        self.play_btn.setText('...')
        wem_id = info['file'].replace('.wem', '')
        self.window.request_audio(wem_id, info['subdir'], self._on_audio_ready)

    def _on_audio_ready(self, wav_path):
        if not wav_path:
            self.play_btn.setText('✗')
            return
        self.window.play_path(wav_path, self)

    def set_playing(self):
        self.is_playing = True
        self.play_btn.setText('■')

    def set_idle(self):
        self.is_playing = False
        self.play_btn.setText('▶')

    def save_audio(self):
        info = self._current_wem()
        if not info:
            return
        wem_id = info['file'].replace('.wem', '')
        default_name = f'{wem_id}.wav'
        dest, _ = QFileDialog.getSaveFileName(self, 'Save audio as', default_name)
        if not dest:
            return
        try:
            ok = csrc.export_wav(self.window.media, self.window.current_language(),
                                  info['subdir'], wem_id, dest)
        except Exception:
            logger.exception(f'export_wav crashed for wem_id={wem_id}')
            ok = False
        if not ok:
            QMessageBox.warning(self, 'Export failed',
                                 f'Could not extract/convert that line.\n\nSee app.log for details:\n{LOG_PATH}')


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.paks_dir = None
        self.media = None
        self.chapters = {}   # code -> {'name','entries','event_targets','subtitle_target','loaded'}
        self.barks = {}      # character -> category -> {'targets','entries'}
        self._chapter_items = {}   # code -> QTreeWidgetItem, see _chapter_label
        self.audio_threads = []   # keep AudioThreads alive while running
        self._list_thread = None
        self._node_thread = None
        self.now_playing_row = None   # LineRow currently showing the '■' stop state
        self._current_audio_path = None   # .wav path to delete once playback moves on -- see _cleanup_audio_file

        self.setWindowTitle('Campaign Extracted')
        self.resize(1150, 700)

        self.player = QMediaPlayer(self)
        self.audio_out = QAudioOutput(self)
        self.player.setAudioOutput(self.audio_out)
        self.player.mediaStatusChanged.connect(self._on_media_status_changed)
        self.player.positionChanged.connect(self._on_position_changed)
        self.player.durationChanged.connect(self._on_duration_changed)

        splitter = QSplitter(Qt.Horizontal)

        self.nav_tree = QTreeWidget()
        self.nav_tree.setMinimumWidth(160)
        self.nav_tree.setHeaderHidden(True)
        self.nav_tree.setIndentation(10)   # half Qt's default 20px step, applied uniformly at every depth
        self.nav_tree.currentItemChanged.connect(lambda *_: self._on_selection_changed())
        self.nav_tree.itemClicked.connect(self._on_tree_item_clicked)
        splitter.addWidget(self.nav_tree)
        splitter.setCollapsible(0, False)   # never let it be dragged down to nothing

        main_panel = QWidget()
        main_layout = QVBoxLayout(main_panel)
        main_layout.setContentsMargins(0, 0, 0, 0)

        top_bar = QWidget()
        top_layout = QHBoxLayout(top_bar)
        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText('search within the selected chapter/category...')
        self.search_box.textChanged.connect(self.render_lines)
        top_layout.addWidget(self.search_box, stretch=1)

        self.lang_box = QComboBox()
        self.lang_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.lang_box.currentTextChanged.connect(lambda *_: self._on_language_changed())
        top_layout.addWidget(self.lang_box)

        self.stats_label = QLabel('')
        top_layout.addWidget(self.stats_label)

        change_folder_btn = QPushButton('Change Game Folder...')
        change_folder_btn.clicked.connect(self.change_folder)
        top_layout.addWidget(change_folder_btn)

        main_layout.addWidget(top_bar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.lines_container = QWidget()
        self.lines_layout = QVBoxLayout(self.lines_container)
        self.lines_layout.setSpacing(0)
        self.lines_layout.setContentsMargins(0, 0, 0, 0)
        self.scroll.setWidget(self.lines_container)
        main_layout.addWidget(self.scroll)
        self._show_center_message('Select a chapter or a bark category on the left to view its lines.')

        playback_bar = QWidget()
        playback_bar.setObjectName('playbackBar')
        playback_layout = QHBoxLayout(playback_bar)
        playback_layout.setContentsMargins(14, 6, 14, 6)
        self.seek_bar = QSlider(Qt.Horizontal)
        self.seek_bar.setRange(0, 0)
        self.seek_bar.sliderMoved.connect(self.player.setPosition)
        playback_layout.addWidget(self.seek_bar, stretch=1)
        self.time_label = QLabel('0:00 / 0:00')
        playback_layout.addWidget(self.time_label)
        playback_bar.setVisible(False)
        self.playback_bar = playback_bar
        main_layout.addWidget(playback_bar)

        splitter.addWidget(main_panel)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([276, 874])   # nav default width, ~20% wider than the old fixed 230
        self.setCentralWidget(splitter)
        # STYLE itself is applied app-wide in main() -- a per-widget
        # setStyleSheet() here wouldn't reach QProgressDialog/QMessageBox,
        # which are separate top-level windows even when given this as
        # their parent, and were showing up with native (green) widgets.

    def start_load(self, paks_dir):
        """(Re)loads the fast chapter/bark index from paks_dir, replacing
        whatever's currently shown once it succeeds. Safe to call again
        later (see change_folder) -- a failure or cancel leaves the current
        state alone instead of tearing the window down. This is now just
        the fast list-and-bucket pass (seconds, not minutes) -- per-chapter
        and per-bark-category audio loads happen lazily, see
        _on_selection_changed."""
        progress = QProgressDialog('Reading Paks folder...', 'Cancel', 0, 100, self)
        progress.setWindowTitle('Campaign Extracted')
        progress.setMinimumDuration(300)   # this pass is now only ~seconds -- don't flash the dialog for nothing
        progress.show()

        thread = ListThread(paks_dir)
        self._list_thread = thread   # keep alive until done/failed/cancelled fires

        def on_progress(msg, percent):
            progress.setLabelText(msg)
            progress.setValue(percent)

        def on_done(chapters, barks, media):
            progress.close()
            self._list_thread = None
            if not chapters:
                QMessageBox.warning(
                    self, 'No dialogue found',
                    'The pak set was read but no chapters came out of it.\n\n'
                    f'Check the log for details:\n{LOG_PATH}'
                )
            if not media['pak_paths']:
                QMessageBox.warning(
                    self, 'Audio unavailable',
                    'Dialogue loaded fine, but no classic .pak file with audio '
                    f'media could be found. Check the log for details:\n{LOG_PATH}'
                )
            self.paks_dir = paks_dir
            self._apply_list_result(chapters, barks, media)

        def on_failed(err):
            progress.close()
            self._list_thread = None
            logger.error(f'list_and_bucket failed: {err}')
            QMessageBox.critical(
                self, 'Failed to read Paks',
                f'{err}\n\nSee the log for details:\n{LOG_PATH}'
            )
            if not self.chapters:
                # first-ever load failed -- there's nothing to fall back to
                sys.exit(1)

        def on_cancelled():
            progress.close()
            self._list_thread = None

        progress.canceled.connect(thread.requestInterruption)
        thread.progress.connect(on_progress)
        thread.done.connect(on_done)
        thread.failed.connect(on_failed)
        thread.cancelled.connect(on_cancelled)
        thread.start()

    def _apply_list_result(self, chapters, barks, media):
        self.chapters = chapters
        self.barks = barks
        self.media = media

        self.nav_tree.clear()
        self._chapter_items = {}   # code -> QTreeWidgetItem, so _load_node can refresh the count after loading

        chapters_root = QTreeWidgetItem(['Chapters'])
        chapters_root.setFlags(chapters_root.flags() & ~Qt.ItemIsSelectable)
        self.nav_tree.addTopLevelItem(chapters_root)
        for code in sorted(self.chapters, key=chapter_sort_key):
            item = QTreeWidgetItem([self._chapter_label(code)])
            item.setData(0, Qt.UserRole, ('chapter', code))
            chapters_root.addChild(item)
            self._chapter_items[code] = item

        if self.barks:
            barks_root = QTreeWidgetItem(['Character Barks'])
            barks_root.setFlags(barks_root.flags() & ~Qt.ItemIsSelectable)
            self.nav_tree.addTopLevelItem(barks_root)
            for character in sorted(self.barks):
                cats = self.barks[character]
                total = sum(len(b['targets']) for b in cats.values())
                char_item = QTreeWidgetItem([f'{character} ({total})'])
                char_item.setFlags(char_item.flags() & ~Qt.ItemIsSelectable)
                barks_root.addChild(char_item)
                for category in sorted(cats):
                    bucket = cats[category]
                    cat_item = QTreeWidgetItem([f'{category} ({len(bucket["targets"])})'])
                    cat_item.setData(0, Qt.UserRole, ('bark', character, category))
                    char_item.addChild(cat_item)

        chapters_root.setExpanded(True)

        languages = self._known_languages()
        self.lang_box.blockSignals(True)
        self.lang_box.clear()
        self.lang_box.addItems(languages)
        self.lang_box.setMinimumContentsLength(max((len(l) for l in languages), default=0))
        if DEFAULT_LANGUAGE in languages:
            self.lang_box.setCurrentText(DEFAULT_LANGUAGE)
        self.lang_box.blockSignals(False)

        self.search_box.blockSignals(True)
        self.search_box.clear()
        self.search_box.blockSignals(False)

        # no auto-selection -- start on the empty state and let the user pick
        self.render_lines()

    def change_folder(self):
        root = prompt_for_game_root(self)
        if not root:
            return
        paks_dir = resolve_paks_dir(root)
        config = load_config()
        config['game_root'] = root
        save_config(config)
        logger.info(f'game folder changed, using paks_dir={paks_dir}')
        self.start_load(paks_dir)

    def _chapter_label(self, code):
        """Before a chapter is loaded, its count is the number of scripted
        event/audio assets (event_targets) -- a fast proxy available
        straight from listing, since an event file doesn't always line up
        1:1 with a dialogue line (see load_chapter). Once it's actually
        loaded, use the real line count instead so the nav tree stops
        disagreeing with what's on screen."""
        ch = self.chapters[code]
        base = f"{code} — {ch['name']}" if ch['name'] else code
        count = len(ch['entries']) if ch['entries'] is not None else len(ch['event_targets'])
        return f'{base} ({count})'

    def _known_languages(self):
        """The language dropdown no longer depends on scanning loaded
        entries (most bark data isn't loaded yet) -- every language the
        game supports is already known statically via the locres culture
        table, so just use that."""
        ordered = sorted(csrc.LOCRES_CULTURE_BY_LANGUAGE.keys())
        if DEFAULT_LANGUAGE in ordered:
            ordered.remove(DEFAULT_LANGUAGE)
            ordered.insert(0, DEFAULT_LANGUAGE)
        return ordered or [DEFAULT_LANGUAGE]

    def current_language(self):
        return self.lang_box.currentText() or DEFAULT_LANGUAGE

    def current_selection(self):
        """(kind, ...) tuple stashed on the current tree item, or None if
        an organizational node (e.g. 'Chapters', a character) is selected."""
        item = self.nav_tree.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def _on_tree_item_clicked(self, item, _column):
        """Native branch decoration handles the arrow itself; this just
        extends the click target to the whole row instead of only that
        small arrow."""
        if item.childCount() > 0:
            item.setExpanded(not item.isExpanded())

    def _loaded_entries_for(self, selection):
        """The entries list for a chapter/bark selection if it's been
        loaded, else None -- None either means nothing is selected, or the
        selected node hasn't been opened yet."""
        if selection and selection[0] == 'chapter':
            return self.chapters.get(selection[1], {}).get('entries')
        if selection and selection[0] == 'bark':
            _, character, category = selection
            bucket = self.barks.get(character, {}).get(category)
            return (bucket or {}).get('entries')
        return None

    def _on_selection_changed(self):
        """Both a chapter and a bark category are fully lazy -- neither has
        anything loaded until the first time they're selected (see
        content_source.load_chapter/load_bark_category)."""
        self.stop_playback()
        selection = self.current_selection()
        if self._loaded_entries_for(selection) is None and selection is not None:
            self._load_node(selection)
        else:
            self.render_lines()

    def _on_language_changed(self):
        """Text for a language other than SOURCE_LANGUAGE is fetched lazily
        too -- most sessions only ever look at one language, so this only
        pays for a locres fetch the first time some language actually gets
        selected, and only for whatever's on screen right now (already-
        loaded chapters/categories the user isn't currently viewing pick up
        the fetched text next time they're opened, via
        content_source.apply_cached_language)."""
        self.stop_playback()
        selection = self.current_selection()
        entries = self._loaded_entries_for(selection)
        language = self.current_language()
        if not entries or language == DEFAULT_LANGUAGE:
            self.render_lines()
            return
        if language in self.media.get('locres_by_lang', {}):
            csrc.apply_cached_language(entries, self.media, language)
            self.render_lines()
        else:
            self._load_language_for_view(language, entries)

    def _load_node(self, selection):
        self.nav_tree.setEnabled(False)
        self.search_box.setEnabled(False)
        self._show_loading('Loading…')

        language = self.current_language()
        if selection[0] == 'chapter':
            ch = self.chapters[selection[1]]
            thread = NodeLoadThread(csrc.load_chapter, self.paks_dir, ch, self.media, language)
        else:
            _, character, category = selection
            bucket = self.barks[character][category]
            thread = NodeLoadThread(csrc.load_bark_category, self.paks_dir, bucket, self.media, language)
        self._node_thread = thread

        def on_progress(msg, percent):
            self._loading_label.setText(msg)
            self._loading_bar.setValue(percent)

        def finish():
            self.nav_tree.setEnabled(True)
            self.search_box.setEnabled(True)
            self._node_thread = None
            if selection[0] == 'chapter':
                item = self._chapter_items.get(selection[1])
                if item is not None:
                    item.setText(0, self._chapter_label(selection[1]))
            # selection may have moved on while this was loading
            if self.current_selection() == selection:
                self.render_lines()

        def on_failed(err):
            logger.error(f'node load failed: {err}')
            QMessageBox.warning(
                self, 'Load failed',
                f'Could not load that section.\n\nSee app.log for details:\n{LOG_PATH}')
            finish()

        thread.progress.connect(on_progress)
        thread.done.connect(finish)
        thread.failed.connect(on_failed)
        thread.cancelled.connect(finish)
        thread.start()

    def _load_language_for_view(self, language, entries):
        # deliberately leaves lang_box itself enabled -- disabling it here
        # (from inside its own currentTextChanged handler) is what caused
        # the combo box to need a second click before a selection visibly
        # stuck; nav_tree/search_box are unrelated widgets so disabling
        # those mid-load is safe.
        self.nav_tree.setEnabled(False)
        self.search_box.setEnabled(False)
        self._show_loading(f'Loading {language}…')

        thread = NodeLoadThread(csrc.ensure_language, entries, self.paks_dir, self.media, language)
        self._node_thread = thread

        def on_progress(msg, percent):
            self._loading_label.setText(msg)
            self._loading_bar.setValue(percent)

        def finish():
            self.nav_tree.setEnabled(True)
            self.search_box.setEnabled(True)
            self._node_thread = None
            self.render_lines()

        def on_failed(err):
            logger.error(f'language load failed: {err}')
            finish()

        thread.progress.connect(on_progress)
        thread.done.connect(finish)
        thread.failed.connect(on_failed)
        thread.cancelled.connect(finish)
        thread.start()
        thread.cancelled.connect(finish)
        thread.start()

    def _clear_lines_layout(self):
        while self.lines_layout.count():
            item = self.lines_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

    def _show_center_message(self, text):
        """Puts a single centered message in the results area, replacing
        whatever rows/placeholder were there -- used for both the empty
        state and (via _show_loading) the loading state, so the toolbar
        above it never has to move regardless of what's showing below."""
        self._clear_lines_layout()
        self.lines_layout.addStretch(1)
        label = QLabel(text)
        label.setObjectName('emptyState')
        label.setAlignment(Qt.AlignCenter)
        label.setWordWrap(True)
        self.lines_layout.addWidget(label)
        self.lines_layout.addStretch(1)
        return label

    def _show_loading(self, text):
        self._clear_lines_layout()
        self.lines_layout.addStretch(1)
        container = QWidget()
        v = QVBoxLayout(container)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)
        self._loading_label = QLabel(text)
        self._loading_label.setObjectName('emptyState')
        self._loading_label.setAlignment(Qt.AlignCenter)
        v.addWidget(self._loading_label)
        self._loading_bar = QProgressBar()
        self._loading_bar.setFixedWidth(280)
        self._loading_bar.setRange(0, 100)
        self._loading_bar.setTextVisible(False)
        v.addWidget(self._loading_bar, alignment=Qt.AlignHCenter)
        self.lines_layout.addWidget(container, alignment=Qt.AlignHCenter)
        self.lines_layout.addStretch(1)

    def render_lines(self):
        # about to destroy whatever rows exist -- drop the reference so a
        # later stop/end-of-media signal doesn't touch a deleted widget
        self.now_playing_row = None

        lang = self.current_language()
        query = self.search_box.text().strip().lower()
        selection = self.current_selection()
        entries = self._loaded_entries_for(selection) or []

        if query:
            entries = [e for e in entries if
                       query in ((e.get('subtitles') or {}).get(lang) or e.get('text') or '').lower()
                       or query in (e.get('character') or '').lower()
                       or query in (e.get('line_id') or '').lower()]
            entries.sort(key=lambda e: e['line_id'])
            self.stats_label.setText(f'{len(entries)} matches')
        else:
            self.stats_label.setText(f'{len(entries)} lines')

        if not query and not selection:
            self._show_center_message('Select a chapter or a bark category on the left to view its lines.')
            return

        self._clear_lines_layout()
        for e in entries:
            row = LineRow(e, self)
            self.lines_layout.addWidget(row)
        self.lines_layout.addStretch(1)

    def request_audio(self, wem_id, subdir, callback):
        thread = AudioThread(self.media, self.current_language(), subdir, wem_id)
        thread.ready.connect(lambda _id, wav: callback(wav))
        thread.finished.connect(lambda: self.audio_threads.remove(thread) if thread in self.audio_threads else None)
        self.audio_threads.append(thread)
        thread.start()

    def play_path(self, path, row):
        if self.now_playing_row is not None and self.now_playing_row is not row:
            self.now_playing_row.set_idle()
        self._cleanup_audio_file(self._current_audio_path)   # previous line's files aren't kept around
        self._current_audio_path = path
        self.now_playing_row = row
        row.set_playing()
        self.player.setSource(QUrl.fromLocalFile(path))
        self.player.play()
        self.playback_bar.setVisible(True)

    def stop_playback(self):
        self.player.stop()
        if self.now_playing_row is not None:
            self.now_playing_row.set_idle()
            self.now_playing_row = None
        self.playback_bar.setVisible(False)
        self.seek_bar.setValue(0)
        self._cleanup_audio_file(self._current_audio_path)
        self._current_audio_path = None

    def _cleanup_audio_file(self, path):
        """resolve_wav() deliberately doesn't cache across plays (see its
        docstring) -- this is the other half of that: once a line's audio
        is no longer needed, its .wav/.wem pair is deleted right away
        instead of sitting in ./_cache/audio for the rest of the session.
        Best-effort: on Windows the player may still hold the file open for
        a beat after stop(), in which case this just no-ops and the next
        clean exit's cleanup_cache() sweeps it anyway."""
        if not path:
            return
        try:
            os.remove(path)
        except OSError:
            pass
        wem_path = os.path.splitext(path)[0] + '.wem'
        try:
            os.remove(wem_path)
        except OSError:
            pass

    def _on_media_status_changed(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia and self.now_playing_row is not None:
            self.now_playing_row.set_idle()
            self.now_playing_row = None
            self.playback_bar.setVisible(False)
            self.seek_bar.setValue(0)
            self._cleanup_audio_file(self._current_audio_path)
            self._current_audio_path = None

    def _on_position_changed(self, position_ms):
        if not self.seek_bar.isSliderDown():
            self.seek_bar.setValue(position_ms)
        self.time_label.setText(f'{_fmt_ms(position_ms)} / {_fmt_ms(self.player.duration())}')

    def _on_duration_changed(self, duration_ms):
        self.seek_bar.setRange(0, duration_ms)

    def closeEvent(self, event):
        """Give any in-flight list/node-load thread a chance to stop
        cleanly on a normal close (the X button, right-clicking the
        taskbar icon and choosing Close, or Task Manager's End Task while
        the app is still responsive all deliver a WM_CLOSE here). This is
        the nice path; win_job's Job Object is the backstop for the case
        where the process gets hard-killed and none of this code runs at
        all -- see win_job.py."""
        threads = [t for t in (self._list_thread, self._node_thread) if t and t.isRunning()]
        if threads:
            logger.info(f'closing while {len(threads)} background thread(s) running -- requesting interruption')
            for t in threads:
                t.requestInterruption()
            for t in threads:
                t.wait(2000)
        super().closeEvent(event)


STYLE = """
QMainWindow, QWidget { background: #0b0d0f; color: #d6dfe5; font-family: 'Consolas', monospace; }
QTreeWidget { background: #111417; border: none; border-right: 1px solid #222b31; font-size: 12px; padding-left: 8px; }
QTreeWidget::item { padding: 6px 4px; color: #7a8892; }
QTreeWidget::item:selected { background: #161b1e; color: #7bb5de; border-left: 2px solid #7bb5de; }
QLineEdit, QComboBox { background: #161b1e; border: 1px solid #222b31; padding: 6px; color: #d6dfe5; font-size: 13px; }
#lineRow { border-bottom: 1px solid #161b1e; }
#numLabel { color: #657e90; font-size: 11px; }
#textLabel { font-size: 13px; }
#emptyText { color: #657e90; font-style: italic; font-size: 13px; }
#wemLabel { color: #7a8892; font-size: 11px; }
QPushButton { background: none; border: 1px solid #222b31; color: #7a8892; padding: 4px; }
QPushButton:hover { border-color: #44647a; color: #7bb5de; }
#emptyState { color: #6a7f8c; font-size: 13px; }
#playbackBar { background: #111417; border-top: 1px solid #222b31; }
#playbackBar QLabel { color: #7a8892; font-size: 11px; padding: 0 10px; }
QSlider::groove:horizontal { height: 4px; background: #222b31; border-radius: 2px; }
QSlider::handle:horizontal { width: 12px; margin: -5px 0; background: #7bb5de; border-radius: 6px; }
QSlider::sub-page:horizontal { background: #44647a; border-radius: 2px; }
QProgressBar { background: #161b1e; border: 1px solid #222b31; border-radius: 2px; color: #d6dfe5; text-align: center; }
QProgressBar::chunk { background: #7bb5de; border-radius: 2px; }
QMessageBox, QFileDialog, QProgressDialog { background: #0b0d0f; color: #d6dfe5; }
"""


def _ensure_tools(app):
    """Blocks (with a simple progress dialog) until retoc/repak/vgmstream
    are present under tools/, downloading+verifying any that are missing.
    Only does anything on first launch -- see tool_fetch.py. Exits the
    process on failure, since nothing else in the app can work without
    these."""
    missing = tool_fetch.missing_tools()
    if not missing:
        return

    progress = QProgressDialog('Downloading required tools...', None, 0, len(missing))
    progress.setWindowTitle('Campaign Extracted -- first-time setup')
    progress.setMinimumDuration(0)
    progress.setCancelButton(None)

    def on_progress(name, index, total):
        progress.setLabelText(f'Downloading {name} ({index + 1}/{total})...')
        progress.setValue(index)
        app.processEvents()

    try:
        tool_fetch.ensure_tools(progress_cb=on_progress)
    except tool_fetch.ToolFetchError as e:
        progress.close()
        logger.error(f'tool fetch failed: {e}')
        QMessageBox.critical(
            None, 'Setup failed',
            f'{e}\n\nSee the log for details:\n{LOG_PATH}'
        )
        sys.exit(1)
    progress.close()


def main():
    win_job.enable_kill_on_close()  # before any retoc/repak subprocess is ever spawned

    app = QApplication(sys.argv)
    app.setStyleSheet(STYLE)   # app-wide so QProgressDialog/QMessageBox pick it up too
    app.aboutToQuit.connect(csrc.cleanup_cache)
    logger.info(f'--- starting, SCRIPT_DIR={SCRIPT_DIR} ---')

    _ensure_tools(app)  # first-launch-only download of retoc/repak/vgmstream, see tool_fetch.py

    window = MainWindow()
    window.show()

    config = load_config()
    paks_dir = resolve_paks_dir(config.get('game_root'))

    if not paks_dir:
        root = prompt_for_game_root(window)
        if not root:
            sys.exit(0)
        paks_dir = resolve_paks_dir(root)
        config['game_root'] = root
        save_config(config)
    logger.info(f'using paks_dir={paks_dir}')

    window.start_load(paks_dir)
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
