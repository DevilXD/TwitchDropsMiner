from __future__ import annotations

import os
import re
import sys
import shlex
import ctypes
import asyncio
import logging
import plistlib
from pathlib import Path
from collections import abc
from textwrap import dedent
from math import log10, ceil
from dataclasses import dataclass
from functools import partial, cached_property
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict, NoReturn, cast, TYPE_CHECKING

from yarl import URL
from PySide6.QtCore import Qt, QEvent, QCoreApplication
from PySide6.QtGui import (
    QIcon,
    QColor,
    QCursor,
    QPixmap,
    QPalette,
    QShortcut,
    QKeySequence,
    QSessionManager,
    QFontDatabase,
    QGuiApplication,
)
from PySide6.QtWidgets import (
    QMenu,
    QFrame,
    QLabel,
    QStyle,
    QWidget,
    QCheckBox,
    QComboBox,
    QGroupBox,
    QLineEdit,
    QTabWidget,
    QGridLayout,
    QHBoxLayout,
    QListWidget,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyleFactory,
    QTreeWidget,
    QVBoxLayout,
    QApplication,
    QHeaderView,
    QProgressBar,
    QPlainTextEdit,
    QSystemTrayIcon,
    QTreeWidgetItem,
    QAbstractItemView,
)

from translate import _
from cache import ImageCache
from exceptions import MinerException, ExitRequest
from utils import resource_path, webopen, task_wrapper, Game, _T
from constants import (
    MAX_INT,
    SELF_PATH,
    IS_PACKAGED,
    SCRIPTS_PATH,
    WINDOW_TITLE,
    LOGGING_LEVELS,
    MAX_WEBSOCKETS,
    WS_TOPICS_LIMIT,
    OUTPUT_FORMATTER,
    State,
    URLType,
    PriorityMode,
)
if sys.platform == "win32":
    from registry import RegistryKey, ValueType, ValueNotFound


if TYPE_CHECKING:
    from PySide6.QtGui import QCloseEvent, QEnterEvent, QFocusEvent, QMouseEvent

    from twitch import Twitch
    from channel import Channel
    from settings import Settings
    from inventory import DropsCampaign, TimedDrop


logger = logging.getLogger("TwitchDrops")
DIGITS = ceil(log10(WS_TOPICS_LIMIT))
# Text colors used to signal a status, as (light background, dark background) pairs.
# The variant is picked based on the current palette, so that they stay readable in both modes.
TONES: dict[str, tuple[str, str]] = {
    "green": ("#008000", "#5cc85c"),
    "yellow": ("#b8860b", "#e6b84c"),
    "red": ("#d00000", "#ff6b6b"),
    # background of the currently watched channel in the channel list
    "watching": ("#b3b3b3", "#4a4a4a"),
}


######################
# GUI ELEMENTS START #
######################


def _is_dark(palette: QPalette) -> bool:
    return palette.color(QPalette.ColorRole.Window).lightness() < 128


def tone_color(tone: str, palette: QPalette | None = None) -> QColor:
    if palette is None:
        palette = QApplication.palette()
    if tone == "link":
        return palette.color(QPalette.ColorRole.Link)
    return QColor(TONES[tone][_is_dark(palette)])


def set_tone(widget: QWidget, tone: str | None) -> None:
    """
    Sets the text color of the widget to the one specified by the tone.
    Use None to restore the default text color.
    """
    widget.setProperty("tone", tone or '')
    apply_tone(widget)


def apply_tone(widget: QWidget) -> None:
    tone: str = widget.property("tone") or ''
    # NOTE: An empty palette makes the widget inherit all of its colors again
    palette = QPalette()
    if tone:
        color = tone_color(tone)
        palette.setColor(QPalette.ColorRole.WindowText, color)
        palette.setColor(QPalette.ColorRole.Text, color)
    widget.setPalette(palette)


def char_width(widget: QWidget, chars: int) -> int:
    # approximates the Tk way of specifying widths in characters
    return widget.fontMetrics().horizontalAdvance('0') * chars


class _GUIOutputHandler(logging.Handler):
    def __init__(self, output: GUIManager):
        super().__init__()
        self._output = output

    def emit(self, record):
        self._output.print(self.format(record))


class _MainWindow(QMainWindow):
    def __init__(self, manager: GUIManager):
        super().__init__()
        self._manager = manager
        self.allow_close: bool = False

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.allow_close:
            event.accept()
            return
        # the window itself is closed later on, at the end of the closing sequence
        event.ignore()
        self._manager.close()


class PlaceholderEntry(QLineEdit):
    def __init__(
        self,
        master: QWidget,
        *,
        placeholder: str,
        prefill: str = '',
        text: str = '',
        width: int | None = None,
        password: bool = False,
    ):
        super().__init__(text, master)
        self._prefill: str = prefill
        self.setPlaceholderText(placeholder)
        if password:
            self.setEchoMode(QLineEdit.EchoMode.Password)
        if width is not None:
            self.setMinimumWidth(char_width(self, width))

    def focusInEvent(self, event: QFocusEvent) -> None:
        super().focusInEvent(event)
        if self._prefill and not self.text():
            self.setText(self._prefill)

    def get(self) -> str:
        return self.text()

    def replace(self, content: str) -> None:
        self.setText(content)


class PlaceholderCombobox(QComboBox):
    def __init__(self, master: QWidget, *, placeholder: str, width: int | None = None):
        super().__init__(master)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        if width is not None:
            self.setMinimumContentsLength(width)
        line_edit = self.lineEdit()
        assert line_edit is not None
        line_edit.setPlaceholderText(placeholder)
        self.clear_text()

    def get(self) -> str:
        return self.currentText()

    def clear_text(self) -> None:
        self.setCurrentIndex(-1)
        self.clearEditText()

    def set_values(self, values: abc.Iterable[str]) -> None:
        text = self.currentText()
        self.clear()
        self.addItems(list(values))
        self.setCurrentIndex(-1)
        self.setEditText(text)


class MouseOverLabel(QLabel):
    def __init__(
        self, master: QWidget, *, text: str = '', alt_text: str = '', reverse: bool = False
    ) -> None:
        super().__init__(master)
        self._org_text: str = text
        self._alt_text: str = alt_text
        self._alt_reverse: bool = reverse
        self._set_shown(hovered=False)

    def _set_shown(self, *, hovered: bool) -> None:
        if self._org_text and self._alt_text:
            # show the alternative text when hovered, or the other way around if reversed
            self.setText(self._alt_text if hovered != self._alt_reverse else self._org_text)
        else:
            self.setText(self._org_text or self._alt_text)

    def enterEvent(self, event: QEnterEvent) -> None:
        self._set_shown(hovered=True)
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._set_shown(hovered=False)
        super().leaveEvent(event)


class LinkLabel(QLabel):
    def __init__(self, master: QWidget, *, link: str, text: str, tone: str = "link") -> None:
        super().__init__(text, master)
        self._link: str = link
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        font = self.font()
        font.setUnderline(True)
        self.setFont(font)
        set_tone(self, tone)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            webopen(self._link)
        super().mouseReleaseEvent(event)


class SelectCombobox(QComboBox):
    def __init__(
        self,
        master: QWidget,
        *,
        values: list[str] | tuple[str, ...],
        current: str,
        command: abc.Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(master)
        self.addItems(list(values))
        self.setCurrentText(current)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        if command is not None:
            # NOTE: 'activated' fires only for user selections, not for programmatic changes
            self.activated.connect(lambda index: command(self.itemText(index)))


def group_box(master: QWidget, title: str) -> tuple[QGroupBox, QGridLayout]:
    frame = QGroupBox(title, master)
    layout = QGridLayout(frame)
    layout.setContentsMargins(6, 4, 6, 6)
    return (frame, layout)


###########################################
# GUI ELEMENTS END / GUI DEFINITION START #
###########################################


class StatusBar:
    def __init__(self, manager: GUIManager, master: QWidget, layout: QGridLayout):
        frame, frame_layout = group_box(master, _("gui", "status", "name"))
        layout.addWidget(frame, 0, 0, 1, 3)
        self._label = QLabel(frame)
        frame_layout.addWidget(self._label, 0, 0)

    def update(self, text: str):
        self._label.setText(text)

    def clear(self):
        self._label.setText('')


class _WSEntry(TypedDict):
    status: str
    topics: int


class WebsocketStatus:
    def __init__(self, manager: GUIManager, master: QWidget, layout: QGridLayout):
        frame, frame_layout = group_box(master, _("gui", "websocket", "name"))
        layout.addWidget(frame, 1, 0)
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        names = QLabel(
            '\n'.join(
                _("gui", "websocket", "websocket").format(id=i)
                for i in range(1, MAX_WEBSOCKETS + 1)
            ),
            frame,
        )
        self._status_label = QLabel(frame)
        self._topics_label = QLabel(frame)
        for label in (names, self._status_label, self._topics_label):
            label.setFont(font)
            label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._status_label.setMinimumWidth(char_width(self._status_label, 16))
        self._topics_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        self._topics_label.setMinimumWidth(char_width(self._topics_label, DIGITS * 2 + 1))
        frame_layout.addWidget(names, 0, 0)
        frame_layout.addWidget(self._status_label, 0, 1)
        frame_layout.addWidget(self._topics_label, 0, 2)
        frame_layout.setRowStretch(1, 1)
        self._items: dict[int, _WSEntry | None] = {i: None for i in range(MAX_WEBSOCKETS)}
        self._update()

    def update(self, idx: int, status: str | None = None, topics: int | None = None):
        if status is None and topics is None:
            raise TypeError("You need to provide at least one of: status, topics")
        entry = self._items.get(idx)
        if entry is None:
            entry = self._items[idx] = _WSEntry(
                status=_("gui", "websocket", "disconnected"), topics=0
            )
        if status is not None:
            entry["status"] = status
        if topics is not None:
            entry["topics"] = topics
        self._update()

    def remove(self, idx: int):
        if idx in self._items:
            del self._items[idx]
            self._update()

    def _update(self):
        status_lines: list[str] = []
        topic_lines: list[str] = []
        for idx in range(MAX_WEBSOCKETS):
            if (item := self._items.get(idx)) is None:
                status_lines.append('')
                topic_lines.append('')
            else:
                status_lines.append(item["status"])
                topic_lines.append(f"{item['topics']:>{DIGITS}}/{WS_TOPICS_LIMIT}")
        self._status_label.setText('\n'.join(status_lines))
        self._topics_label.setText('\n'.join(topic_lines))


@dataclass
class LoginData:
    username: str
    password: str
    token: str


class LoginForm:
    def __init__(self, manager: GUIManager, master: QWidget, layout: QGridLayout):
        self._manager = manager
        frame, frame_layout = group_box(master, _("gui", "login", "name"))
        layout.addWidget(frame, 1, 1)
        frame_layout.setColumnStretch(0, 2)
        frame_layout.setColumnStretch(1, 1)
        frame_layout.setRowStretch(4, 1)
        frame_layout.addWidget(
            QLabel(_("gui", "login", "labels"), frame), 0, 0, Qt.AlignmentFlag.AlignCenter
        )
        self._label = QLabel(frame)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        frame_layout.addWidget(self._label, 0, 1, Qt.AlignmentFlag.AlignCenter)
        # NOTE: The entries aren't currently shown, but are kept for the login data retrieval
        self._login_entry = PlaceholderEntry(frame, placeholder=_("gui", "login", "username"))
        self._pass_entry = PlaceholderEntry(
            frame, placeholder=_("gui", "login", "password"), password=True
        )
        self._token_entry = PlaceholderEntry(frame, placeholder=_("gui", "login", "twofa_code"))
        for entry in (self._login_entry, self._pass_entry, self._token_entry):
            entry.hide()

        self._confirm = asyncio.Event()
        self._button = QPushButton(_("gui", "login", "button"), frame)
        self._button.setEnabled(False)
        self._button.clicked.connect(lambda: self._confirm.set())
        frame_layout.addWidget(self._button, 4, 0, 1, 2, Qt.AlignmentFlag.AlignCenter)
        self.update(_("gui", "login", "logged_out"), None)

    def clear(self, login: bool = False, password: bool = False, token: bool = False):
        clear_all = not login and not password and not token
        if login or clear_all:
            self._login_entry.clear()
        if password or clear_all:
            self._pass_entry.clear()
        if token or clear_all:
            self._token_entry.clear()

    async def wait_for_login_press(self) -> None:
        self._confirm.clear()
        try:
            self._button.setEnabled(True)
            await self._manager.coro_unless_closed(self._confirm.wait())
        finally:
            self._button.setEnabled(False)

    async def ask_login(self) -> LoginData:
        self.update(_("gui", "login", "required"), None)
        # ensure the window isn't hidden into tray when this runs
        self._manager.grab_attention(sound=False)
        while True:
            self._manager.print(_("gui", "login", "request"))
            await self.wait_for_login_press()
            login_data = LoginData(
                self._login_entry.get().strip(),
                self._pass_entry.get(),
                self._token_entry.get().strip(),
            )
            # basic input data validation: 3-25 characters in length, only ascii and underscores
            if (
                not 3 <= len(login_data.username) <= 25
                and re.match(r'^[a-zA-Z0-9_]+$', login_data.username)
            ):
                self.clear(login=True)
                continue
            if len(login_data.password) < 8:
                self.clear(password=True)
                continue
            if login_data.token and len(login_data.token) < 6:
                self.clear(token=True)
                continue
            return login_data

    async def ask_enter_code(self, page_url: URL, user_code: str) -> None:
        self.update(_("gui", "login", "required"), None)
        # ensure the window isn't hidden into tray when this runs
        self._manager.grab_attention(sound=False)
        self._manager.print(_("gui", "login", "request"))
        await self.wait_for_login_press()
        self._manager.print(f"Enter this code on the Twitch's device activation page: {user_code}")
        await asyncio.sleep(4)
        webopen(page_url)

    def update(self, status: str, user_id: int | None):
        if user_id is not None:
            user_str = str(user_id)
        else:
            user_str = "-"
        self._label.setText(f"{status}\n{user_str}")


class _BaseWidgets(TypedDict):
    progress: QProgressBar
    percentage: QLabel
    remaining: QLabel


class _CampaignWidgets(_BaseWidgets):
    name: QLabel
    game: QLabel


class _DropWidgets(_BaseWidgets):
    rewards: QLabel


class CampaignProgress:
    BAR_LENGTH = 420
    BAR_STEPS = 1000
    ALMOST_DONE_SECONDS = 10

    def __init__(self, manager: GUIManager, master: QWidget, layout: QGridLayout):
        self._manager = manager
        frame, frame_layout = group_box(master, _("gui", "progress", "name"))
        layout.addWidget(frame, 2, 0, 1, 2)
        frame_layout.setColumnStretch(0, 2)
        frame_layout.setColumnStretch(1, 1)
        center = Qt.AlignmentFlag.AlignCenter

        def new_bar() -> QProgressBar:
            bar = QProgressBar(frame)
            bar.setRange(0, self.BAR_STEPS)
            bar.setTextVisible(False)
            bar.setMinimumWidth(self.BAR_LENGTH)
            return bar

        self._campaign: _CampaignWidgets = {
            "name": QLabel(frame),  # campaign name
            "game": QLabel(frame),  # game name
            "progress": new_bar(),  # the progress bar
            "percentage": QLabel(frame),  # percentage display string
            "remaining": QLabel(frame),  # time remaining string, filled via _update_time
        }
        self._drop_widgets: _DropWidgets = {
            "rewards": QLabel(frame),  # drop rewards
            "progress": new_bar(),  # as above
            "percentage": QLabel(frame),  # as above
            "remaining": QLabel(frame),  # as above
        }
        game_campaign = QGridLayout()
        game_campaign.setColumnStretch(0, 1)
        game_campaign.setColumnStretch(1, 1)
        frame_layout.addLayout(game_campaign, 0, 0, 1, 2)
        game_campaign.addWidget(QLabel(_("gui", "progress", "game"), frame), 0, 0, center)
        game_campaign.addWidget(self._campaign["game"], 1, 0, center)
        game_campaign.addWidget(QLabel(_("gui", "progress", "campaign"), frame), 0, 1, center)
        game_campaign.addWidget(self._campaign["name"], 1, 1, center)
        frame_layout.addWidget(
            QLabel(_("gui", "progress", "campaign_progress"), frame), 2, 0, 2, 1, center
        )
        frame_layout.addWidget(self._campaign["percentage"], 2, 1, center)
        frame_layout.addWidget(self._campaign["remaining"], 3, 1, center)
        frame_layout.addWidget(self._campaign["progress"], 4, 0, 1, 2)
        separator = QFrame(frame)
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        frame_layout.addWidget(separator, 5, 0, 1, 2)
        frame_layout.addWidget(QLabel(_("gui", "progress", "drop"), frame), 6, 0, 1, 2, center)
        frame_layout.addWidget(self._drop_widgets["rewards"], 7, 0, 1, 2, center)
        frame_layout.addWidget(
            QLabel(_("gui", "progress", "drop_progress"), frame), 8, 0, 2, 1, center
        )
        frame_layout.addWidget(self._drop_widgets["percentage"], 8, 1, center)
        frame_layout.addWidget(self._drop_widgets["remaining"], 9, 1, center)
        frame_layout.addWidget(self._drop_widgets["progress"], 10, 0, 1, 2)
        self._drop: TimedDrop | None = None
        self._seconds: int = 0
        self._timer_task: asyncio.Task[None] | None = None
        self.display(None)

    def _set_progress(self, bar: QProgressBar, progress: float) -> None:
        bar.setValue(round(min(max(progress, 0.0), 1.0) * self.BAR_STEPS))

    def _divmod(self, minutes: int) -> tuple[int, int]:
        if self._seconds < 60 and minutes > 0:
            minutes -= 1
        hours, minutes = divmod(minutes, 60)
        return (hours, minutes)

    def _update_time(self, seconds: int | None = None):
        if seconds is not None:
            self._seconds = seconds
        drop = self._drop
        if drop is not None:
            drop_minutes = drop.remaining_minutes
            campaign_minutes = drop.campaign.remaining_minutes
        else:
            drop_minutes = 0
            campaign_minutes = 0
        dseconds = self._seconds % 60
        hours, minutes = self._divmod(drop_minutes)
        self._drop_widgets["remaining"].setText(
            _("gui", "progress", "remaining").format(time=f"{hours:>2}:{minutes:02}:{dseconds:02}")
        )
        hours, minutes = self._divmod(campaign_minutes)
        self._campaign["remaining"].setText(
            _("gui", "progress", "remaining").format(time=f"{hours:>2}:{minutes:02}:{dseconds:02}")
        )

    async def _timer_loop(self):
        self._update_time(60)
        while self._seconds > 0:
            await asyncio.sleep(1)
            self._seconds -= 1
            self._update_time()
        self._timer_task = None

    def start_timer(self):
        if self._timer_task is None:
            if self._drop is None or self._drop.remaining_minutes <= 0:
                # if we're starting the timer at 0 drop minutes,
                # all we need is a single instant time update setting seconds to 60,
                # to avoid substracting a minute from campaign minutes
                self._update_time(60)
            else:
                self._timer_task = asyncio.create_task(self._timer_loop())

    def stop_timer(self):
        if self._timer_task is not None:
            self._timer_task.cancel()
            self._timer_task = None

    def minute_almost_done(self) -> bool:
        # already or almost done
        return self._timer_task is None or self._seconds <= self.ALMOST_DONE_SECONDS

    def display(self, drop: TimedDrop | None, *, countdown: bool = True, subone: bool = False):
        self._drop = drop
        widgets_drop = self._drop_widgets
        widgets_campaign = self._campaign
        self.stop_timer()
        if drop is None:
            # clear the drop display
            widgets_drop["rewards"].setText("...")
            self._set_progress(widgets_drop["progress"], 0.0)
            widgets_drop["percentage"].setText("-%")
            widgets_campaign["name"].setText("...")
            widgets_campaign["game"].setText("...")
            self._set_progress(widgets_campaign["progress"], 0.0)
            widgets_campaign["percentage"].setText("-%")
            self._update_time(0)
            return
        widgets_drop["rewards"].setText(drop.rewards_text())
        self._set_progress(widgets_drop["progress"], drop.progress)
        widgets_drop["percentage"].setText(f"{drop.progress:6.1%}")
        campaign = drop.campaign
        widgets_campaign["name"].setText(campaign.name)
        widgets_campaign["game"].setText(campaign.game.name)
        self._set_progress(widgets_campaign["progress"], campaign.progress)
        widgets_campaign["percentage"].setText(
            f"{campaign.progress:6.1%} ({campaign.claimed_drops}/{campaign.total_drops})"
        )
        if countdown:
            # restart our seconds update timer
            self.start_timer()
        elif subone:
            # display the current remaining time at 0 seconds (after substracting the minute)
            # this is because the watch loop will substract this minute
            # right after the first watch payload returns with a time update
            self._update_time(0)
        else:
            # display full time with no substracting
            self._update_time(60)


class ConsoleOutput:
    def __init__(self, manager: GUIManager, master: QWidget, layout: QGridLayout):
        frame, frame_layout = group_box(master, _("gui", "output"))
        layout.addWidget(frame, 3, 0, 1, 3)
        # tell master frame that the containing row can expand
        layout.setRowStretch(3, 1)
        self._text = QPlainTextEdit(frame)
        self._text.setReadOnly(True)
        self._text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._text.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self._text.setMinimumSize(
            char_width(self._text, 52), self._text.fontMetrics().lineSpacing() * 10
        )
        frame_layout.addWidget(self._text, 0, 0)

    def print(self, message: str):
        stamp = datetime.now().strftime("%X")
        if '\n' in message:
            message = message.replace('\n', f"\n{stamp}: ")
        self._text.appendPlainText(f"{stamp}: {message}")
        # scroll to the newly added line
        scrollbar = self._text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())


class _ChannelItem(QTreeWidgetItem):
    def __lt__(self, other: QTreeWidgetItem) -> bool:
        tree = self.treeWidget()
        column: int = tree.sortColumn() if tree is not None else 0
        if column == ChannelList.COLUMNS.index("viewers"):
            # sort viewers numerically, channels without a viewer count go last
            return int(self.text(column) or -1) < int(other.text(column) or -1)
        return self.text(column).casefold() < other.text(column).casefold()


class ChannelList:
    COLUMNS = ("channel", "status", "game", "drops", "viewers", "acl_base")

    def __init__(self, manager: GUIManager, master: QWidget, layout: QGridLayout):
        self._manager = manager
        frame, frame_layout = group_box(master, _("gui", "channels", "name"))
        layout.addWidget(frame, 1, 2, 2, 1)
        # tell master frame that the containing column can expand
        layout.setColumnStretch(2, 1)
        frame_layout.setRowStretch(1, 1)
        self._switch_button = QPushButton(_("gui", "channels", "switch"), frame)
        self._switch_button.setEnabled(False)
        switch_state = manager._twitch.state_change(State.CHANNEL_SWITCH)
        self._switch_button.clicked.connect(lambda: switch_state())
        frame_layout.addWidget(self._switch_button, 0, 0, Qt.AlignmentFlag.AlignCenter)
        self._table = table = QTreeWidget(frame)
        table.setRootIsDecorated(False)
        table.setUniformRowHeights(True)
        table.setAllColumnsShowFocus(True)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setColumnCount(len(self.COLUMNS))
        headings = {
            "channel": _("gui", "channels", "headings", "channel"),
            "status": _("gui", "channels", "headings", "status"),
            "game": _("gui", "channels", "headings", "game"),
            "drops": "🎁",
            "viewers": _("gui", "channels", "headings", "viewers"),
            "acl_base": "📋",
        }
        table.setHeaderLabels([headings[cid] for cid in self.COLUMNS])
        header = table.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionsMovable(False)
        header_item = table.headerItem()
        for i, cid in enumerate(self.COLUMNS):
            if cid != "channel":
                header_item.setTextAlignment(i, Qt.AlignmentFlag.AlignCenter)
        # keep the insertion order until the user clicks on one of the headings
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        table.setSortingEnabled(True)
        table.itemSelectionChanged.connect(self._selected)
        frame_layout.addWidget(table, 1, 0)
        self._channel_map: dict[str, Channel] = {}
        self._items: dict[str, _ChannelItem] = {}
        self._watching: str | None = None

    def _selected(self):
        self._switch_button.setEnabled(bool(self._table.selectedItems()))

    def _set(self, iid: str, column: str, value: str):
        self._items[iid].setText(self.COLUMNS.index(column), value)

    def _insert(self, iid: str, values: dict[str, str]):
        item = _ChannelItem([values[cid] for cid in self.COLUMNS])
        for i, cid in enumerate(self.COLUMNS):
            if cid != "channel":
                item.setTextAlignment(i, Qt.AlignmentFlag.AlignCenter)
        self._items[iid] = item
        self._table.addTopLevelItem(item)

    def _paint_watching(self, item: QTreeWidgetItem, watching: bool) -> None:
        for column in range(len(self.COLUMNS)):
            if watching:
                item.setBackground(column, tone_color("watching"))
                item.setForeground(
                    column, QApplication.palette().color(QPalette.ColorRole.Text)
                )
            else:
                item.setData(column, Qt.ItemDataRole.BackgroundRole, None)
                item.setData(column, Qt.ItemDataRole.ForegroundRole, None)

    def apply_theme(self) -> None:
        if self._watching is not None and (item := self._items.get(self._watching)) is not None:
            self._paint_watching(item, True)

    def clear_watching(self):
        if self._watching is not None and (item := self._items.get(self._watching)) is not None:
            self._paint_watching(item, False)
        self._watching = None

    def set_watching(self, channel: Channel):
        self.clear_watching()
        iid = channel.iid
        item = self._items.get(iid)
        if item is None:
            # the channel isn't on the list
            return
        self._watching = iid
        self._paint_watching(item, True)
        self._table.scrollToItem(item)

    def get_selection(self) -> Channel | None:
        if not self._channel_map:
            return None
        selection = self._table.selectedItems()
        if not selection:
            return None
        for iid, item in self._items.items():
            if item is selection[0]:
                return self._channel_map[iid]
        return None

    def clear_selection(self):
        self._table.clearSelection()

    def clear(self):
        self._table.clear()
        self._items.clear()
        self._channel_map.clear()
        self._watching = None

    def display(self, channel: Channel, *, add: bool = False):
        iid = channel.iid
        if not add and iid not in self._channel_map:
            # the channel isn't on the list and we're not supposed to add it
            return
        # ACL-based
        acl_based = "✔" if channel.acl_based else "❌"
        # status
        if channel.online:
            status = _("gui", "channels", "online")
        elif channel.pending_online:
            status = _("gui", "channels", "pending")
        else:
            status = _("gui", "channels", "offline")
        # game
        game = str(channel.game or '')
        # drops
        drops = "✔" if channel.drops_enabled else "❌"
        # viewers
        viewers = ''
        if channel.viewers is not None:
            viewers = str(channel.viewers)
        if iid in self._channel_map:
            self._set(iid, "game", game)
            self._set(iid, "drops", drops)
            self._set(iid, "status", status)
            self._set(iid, "viewers", viewers)
            self._set(iid, "acl_base", acl_based)
        elif add:
            self._channel_map[iid] = channel
            self._insert(
                iid,
                {
                    "game": game,
                    "drops": drops,
                    "status": status,
                    "viewers": viewers,
                    "acl_base": acl_based,
                    "channel": channel.name,
                },
            )

    def remove(self, channel: Channel):
        iid = channel.iid
        self._channel_map.pop(iid, None)
        item = self._items.pop(iid, None)
        if self._watching == iid:
            self._watching = None
        if item is not None:
            index = self._table.indexOfTopLevelItem(item)
            if index >= 0:
                self._table.takeTopLevelItem(index)


class TrayIcon:
    TITLE = "Twitch Drops Miner"

    def __init__(self, manager: GUIManager, master: QTabWidget):
        self._manager = manager
        self.icon: QSystemTrayIcon | None = None
        self._menu: QMenu | None = None
        self._icon_images: dict[str, QIcon] = {
            "pickaxe": QIcon(str(resource_path("icons/pickaxe.ico"))),
            "active": QIcon(str(resource_path("icons/active.ico"))),
            "idle": QIcon(str(resource_path("icons/idle.ico"))),
            "error": QIcon(str(resource_path("icons/error.ico"))),
            "maint": QIcon(str(resource_path("icons/maint.ico"))),
        }
        self._icon_state: str = "pickaxe"
        self._button = QPushButton(_("gui", "tray", "minimize"), master)
        self._button.clicked.connect(lambda: self.minimize())
        # Hides Tray button for macOS
        if sys.platform != "darwin":
            master.setCornerWidget(self._button, Qt.Corner.TopRightCorner)
        else:
            self._button.hide()

    @staticmethod
    def available() -> bool:
        return QSystemTrayIcon.isSystemTrayAvailable()

    def _shorten(self, text: str, by_len: int, min_len: int) -> str:
        if (text_len := len(text)) <= min_len + 3 or by_len <= 0:
            # cannot shorten
            return text
        return text[:-min(by_len + 3, text_len - min_len)] + "..."

    def get_title(self, drop: TimedDrop | None) -> str:
        if drop is None:
            return self.TITLE
        campaign = drop.campaign
        title_parts: list[str] = [
            f"{self.TITLE}\n",
            f"{campaign.game.name}\n",
            drop.rewards_text(),
            f" {drop.progress:.1%} ({campaign.claimed_drops}/{campaign.total_drops})"
        ]
        min_len: int = 30
        max_len: int = 127
        missing_len = len(''.join(title_parts)) - max_len
        if missing_len > 0:
            # try shortening the reward text
            title_parts[2] = self._shorten(title_parts[2], missing_len, min_len)
            missing_len = len(''.join(title_parts)) - max_len
        if missing_len > 0:
            # try shortening the game name
            title_parts[1] = self._shorten(title_parts[1], missing_len, min_len)
            missing_len = len(''.join(title_parts)) - max_len
        if missing_len > 0:
            raise MinerException(f"Title couldn't be shortened: {''.join(title_parts)}")
        return ''.join(title_parts)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.restore()

    def _start(self):
        drop = self._manager.progress._drop
        self._menu = menu = QMenu(self._manager._window)
        show_action = menu.addAction(_("gui", "tray", "show"))
        show_action.triggered.connect(lambda: self.restore())
        menu.setDefaultAction(show_action)
        menu.addSeparator()
        menu.addAction(_("gui", "tray", "quit")).triggered.connect(lambda: self.quit())
        self.icon = QSystemTrayIcon(self._icon_images[self._icon_state], self._manager._window)
        self.icon.setToolTip(self.get_title(drop))
        self.icon.setContextMenu(menu)
        self.icon.activated.connect(self._on_activated)
        self.icon.show()

    def stop(self):
        if self.icon is not None:
            self.icon.hide()
            self.icon.deleteLater()
            self.icon = None
        if self._menu is not None:
            self._menu.deleteLater()
            self._menu = None

    def quit(self):
        self._manager.close()

    def minimize(self):
        if sys.platform == "darwin":
            return
        window = self._manager._window
        if not self.available():
            # there's no tray to hide into - just minimize the window instead
            window.showMinimized()
            return
        if self.icon is None:
            self._start()
        else:
            self.icon.show()
        window.hide()

    def restore(self):
        if self.icon is not None:
            self.icon.hide()
        window = self._manager._window
        window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
        window.show()
        window.raise_()
        window.activateWindow()

    def notify(self, message: str, title: str | None = None, duration: float = 10) -> None:
        # do nothing if the user disabled notifications
        if not self._manager._twitch.settings.tray_notifications:
            return None
        if self.icon is not None:
            self.icon.showMessage(
                title or self.TITLE,
                message,
                self._icon_images[self._icon_state],
                int(duration * 1000),
            )
        return None

    def update_title(self, drop: TimedDrop | None):
        if self.icon is not None:
            self.icon.setToolTip(self.get_title(drop))

    def change_icon(self, state: str):
        if state not in self._icon_images:
            raise ValueError("Invalid icon state")
        self._icon_state = state
        if self.icon is not None:
            self.icon.setIcon(self._icon_images[state])


class Notebook:
    def __init__(self, manager: GUIManager, master: QMainWindow):
        self._nb = QTabWidget(master)
        self._nb.setDocumentMode(False)
        master.setCentralWidget(self._nb)
        # prevent entries from being selected after switching tabs
        self._nb.currentChanged.connect(lambda index: manager.clear_focus())

    @property
    def widget(self) -> QTabWidget:
        return self._nb

    def add_tab(self, widget: QWidget, *, name: str):
        self._nb.addTab(widget, name)

    def current_tab(self) -> int:
        return self._nb.currentIndex()

    def add_view_event(self, callback: abc.Callable[[int], Any]):
        self._nb.currentChanged.connect(callback)


class CampaignDisplay(TypedDict):
    frame: QFrame
    status: QLabel


class InventoryOverview:
    def __init__(self, manager: GUIManager, master: QWidget):
        self._manager = manager
        self._cache: ImageCache = manager._cache
        self._settings: Settings = manager._twitch.settings
        layout = QVBoxLayout(master)
        # Filtering options
        filter_frame = QGroupBox(_("gui", "inventory", "filter", "name"), master)
        filter_layout = QHBoxLayout(filter_frame)
        filter_layout.setContentsMargins(6, 4, 6, 6)
        filter_layout.setSpacing(20)
        filter_layout.addWidget(QLabel(_("gui", "inventory", "filter", "show"), filter_frame))
        self._filters: dict[str, QCheckBox] = {}
        initial: dict[str, bool] = {
            "not_linked": self._settings.priority_mode is PriorityMode.PRIORITY_ONLY,
            "upcoming": True,
            "expired": False,
            "excluded": False,
            "finished": False,
        }
        for name, checked in initial.items():
            checkbox = QCheckBox(_("gui", "inventory", "filter", name), filter_frame)
            checkbox.setChecked(checked)
            self._filters[name] = checkbox
            filter_layout.addWidget(checkbox)
        refresh = QPushButton(_("gui", "inventory", "filter", "refresh"), filter_frame)
        refresh.clicked.connect(lambda: self.refresh())
        filter_layout.addWidget(refresh)
        filter_layout.addStretch(1)
        layout.addWidget(filter_frame)
        # Inventory view
        self._scroll = QScrollArea(master)
        self._scroll.setWidgetResizable(True)
        self._main_frame = QWidget()
        self._main_layout = QVBoxLayout(self._main_frame)
        self._main_layout.setContentsMargins(0, 0, 0, 0)
        self._main_layout.setSpacing(6)
        self._main_layout.addStretch(1)
        self._scroll.setWidget(self._main_frame)
        layout.addWidget(self._scroll, 1)
        self._campaigns: dict[DropsCampaign, CampaignDisplay] = {}
        self._drops: dict[str, QLabel] = {}
        manager.tabs.add_view_event(self._on_tab_switched)

    def _update_visibility(self, campaign: DropsCampaign):
        # True if the campaign is supposed to show, False makes it hidden.
        frame = self._campaigns[campaign]["frame"]
        not_linked = self._filters["not_linked"].isChecked()
        expired = self._filters["expired"].isChecked()
        excluded = self._filters["excluded"].isChecked()
        upcoming = self._filters["upcoming"].isChecked()
        finished = self._filters["finished"].isChecked()
        priority_only = self._settings.priority_mode is PriorityMode.PRIORITY_ONLY
        game_name: str = campaign.game.name
        frame.setVisible(
            campaign.required_minutes > 0  # don't show sub-only campaigns
            and (not_linked or campaign.eligible)
            and (campaign.active or upcoming and campaign.upcoming or expired and campaign.expired)
            and (
                # NOTE: exclusion always wins, same as in the miner itself
                excluded or (
                    game_name not in self._settings.exclude
                    and (not priority_only or game_name in self._settings.priority)
                )
            )
            and (finished or not campaign.finished)
        )

    def _on_tab_switched(self, index: int) -> None:
        if index == 1:
            # refresh only if we're switching to the tab
            self.refresh()

    def get_status(self, campaign: DropsCampaign) -> tuple[str, str]:
        if campaign.active:
            status_text: str = _("gui", "inventory", "status", "active")
            status_tone: str = "green"
        elif campaign.upcoming:
            status_text = _("gui", "inventory", "status", "upcoming")
            status_tone = "yellow"
        else:
            status_text = _("gui", "inventory", "status", "expired")
            status_tone = "red"
        return (status_text, status_tone)

    def refresh(self):
        for campaign in self._campaigns:
            # status
            status_label = self._campaigns[campaign]["status"]
            status_text, status_tone = self.get_status(campaign)
            status_label.setText(status_text)
            set_tone(status_label, status_tone)
            # visibility
            self._update_visibility(campaign)

    async def add_campaign(self, campaign: DropsCampaign) -> None:
        campaign_frame = QFrame(self._main_frame)
        campaign_frame.setFrameShape(QFrame.Shape.StyledPanel)
        campaign_frame.setFrameShadow(QFrame.Shadow.Raised)
        # a slightly different background keeps the cards apart in both light and dark mode
        campaign_frame.setBackgroundRole(QPalette.ColorRole.AlternateBase)
        campaign_frame.setAutoFillBackground(True)
        campaign_frame.hide()
        # keep the stretch item at the end
        self._main_layout.insertWidget(self._main_layout.count() - 1, campaign_frame)
        frame_layout = QGridLayout(campaign_frame)
        frame_layout.setContentsMargins(4, 4, 4, 4)
        frame_layout.setRowStretch(4, 1)
        frame_layout.setColumnStretch(3, 1)
        top_left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        # Name
        name_label = QLabel(campaign.name, campaign_frame)
        name_label.setFixedWidth(char_width(name_label, 45))
        name_label.setWordWrap(True)
        frame_layout.addWidget(name_label, 0, 0, 1, 2)
        # Status
        status_text, status_tone = self.get_status(campaign)
        status_label = QLabel(status_text, campaign_frame)
        set_tone(status_label, status_tone)
        frame_layout.addWidget(status_label, 1, 1, top_left)
        # NOTE: We have to save the campaign's frame and status before any awaits happen,
        # otherwise the campaigns may end up in a different order,
        # if the campaigns are added concurrently.
        self._campaigns[campaign] = {
            "frame": campaign_frame,
            "status": status_label,
        }
        # Starts / Ends
        frame_layout.addWidget(
            MouseOverLabel(
                campaign_frame,
                text=_("gui", "inventory", "ends").format(
                    time=campaign.ends_at.astimezone().replace(microsecond=0, tzinfo=None)
                ),
                alt_text=_("gui", "inventory", "starts").format(
                    time=campaign.starts_at.astimezone().replace(microsecond=0, tzinfo=None)
                ),
                reverse=campaign.upcoming,
            ),
            2, 1, top_left,
        )
        # Linking status
        link_label: QLabel
        if campaign.eligible:
            link_label = QLabel(_("gui", "inventory", "status", "linked"), campaign_frame)
            set_tone(link_label, "green")
        else:
            link_label = LinkLabel(
                campaign_frame,
                link=campaign.link_url,
                text=_("gui", "inventory", "status", "not_linked"),
                tone="red",
            )
        frame_layout.addWidget(link_label, 3, 1, top_left)
        # ACL channels
        acl = campaign.allowed_channels
        if acl:
            if len(acl) <= 5:
                allowed_text: str = '\n'.join(ch.name for ch in acl)
            else:
                allowed_text = '\n'.join(ch.name for ch in acl[:4])
                allowed_text += (
                    f"\n{_('gui', 'inventory', 'and_more').format(amount=len(acl) - 4)}"
                )
        else:
            allowed_text = _("gui", "inventory", "all_channels")
        frame_layout.addWidget(
            QLabel(
                f"{_('gui', 'inventory', 'allowed_channels')}\n{allowed_text}", campaign_frame
            ),
            4, 1, top_left,
        )
        # Image
        image_label = QLabel(campaign_frame)
        image_label.setFixedSize(108, 144)
        frame_layout.addWidget(image_label, 1, 0, 4, 1, Qt.AlignmentFlag.AlignTop)
        # Drops separator
        separator = QFrame(campaign_frame)
        separator.setFrameShape(QFrame.Shape.VLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        frame_layout.addWidget(separator, 0, 2, 5, 1)
        # Drops display
        drops_row = QHBoxLayout()
        drops_row.setSpacing(8)
        frame_layout.addLayout(drops_row, 0, 3, 5, 1)
        drop_labels: list[tuple[TimedDrop, QLabel]] = []
        benefit_labels: list[tuple[URLType, QLabel]] = []
        for drop in campaign.drops:
            drop_frame = QFrame(campaign_frame)
            drop_frame.setFrameShape(QFrame.Shape.StyledPanel)
            drop_layout = QVBoxLayout(drop_frame)
            drop_layout.setContentsMargins(5, 5, 5, 5)
            benefits_row = QHBoxLayout()
            benefits_row.setSpacing(10)
            drop_layout.addLayout(benefits_row)
            for benefit in drop.benefits:
                benefit_layout = QVBoxLayout()
                benefit_image = QLabel(drop_frame)
                benefit_image.setFixedSize(80, 80)
                benefit_layout.addWidget(benefit_image, 0, Qt.AlignmentFlag.AlignHCenter)
                benefit_name = QLabel(benefit.name, drop_frame)
                benefit_name.setAlignment(Qt.AlignmentFlag.AlignCenter)
                benefit_layout.addWidget(benefit_name, 0, Qt.AlignmentFlag.AlignHCenter)
                benefits_row.addLayout(benefit_layout)
                benefit_labels.append((benefit.image_url, benefit_image))
            self._drops[drop.id] = label = QLabel(drop_frame)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            drop_layout.addWidget(label, 0, Qt.AlignmentFlag.AlignHCenter)
            drop_layout.addStretch(1)
            drop_labels.append((drop, label))
            drops_row.addWidget(drop_frame, 0, Qt.AlignmentFlag.AlignTop)
        drops_row.addStretch(1)
        for drop, label in drop_labels:
            self.update_progress(drop, label)
        self._update_visibility(campaign)
        # Images
        campaign_image = await self._cache.get(campaign.image_url, size=(108, 144))
        benefit_images: list[QPixmap] = await asyncio.gather(
            *(self._cache.get(url, (80, 80)) for url, _label in benefit_labels)
        )
        image_label.setPixmap(campaign_image)
        for (_url, benefit_image), pixmap in zip(benefit_labels, benefit_images):
            benefit_image.setPixmap(pixmap)

    def clear(self) -> None:
        for campaign_display in self._campaigns.values():
            frame = campaign_display["frame"]
            frame.hide()
            self._main_layout.removeWidget(frame)
            frame.deleteLater()
        self._drops.clear()
        self._campaigns.clear()

    def update_progress(self, drop: TimedDrop, label: QLabel) -> None:
        progress_text: str
        progress_tone: str | None = None
        if drop.is_claimed:
            progress_tone = "green"
            progress_text = _("gui", "inventory", "status", "claimed")
        elif drop.can_claim:
            progress_tone = "yellow"
            progress_text = _("gui", "inventory", "status", "ready_to_claim")
        elif drop.current_minutes or drop.can_earn():
            progress_text = _("gui", "inventory", "percent_progress").format(
                percent=f"{drop.progress:3.1%}",
                minutes=drop.required_minutes,
            )
            if drop.ends_at < drop.campaign.ends_at:
                # this drop becomes unavailable earlier than the campaign ends
                progress_text += '\n' + _("gui", "inventory", "ends").format(
                    time=drop.ends_at.astimezone().replace(microsecond=0, tzinfo=None)
                )
        else:
            if drop.required_minutes > 0:
                progress_text = _("gui", "inventory", "minutes_progress").format(
                    minutes=drop.required_minutes
                )
            else:
                # required_minutes is zero for subscription-based drops
                progress_text = ''
            if datetime.now(timezone.utc) < drop.starts_at > drop.campaign.starts_at:
                # this drop can only be earned later than the campaign start
                progress_text += '\n' + _("gui", "inventory", "starts").format(
                    time=drop.starts_at.astimezone().replace(microsecond=0, tzinfo=None)
                )
            elif drop.ends_at < drop.campaign.ends_at:
                # this drop becomes unavailable earlier than the campaign ends
                progress_text += '\n' + _("gui", "inventory", "ends").format(
                    time=drop.ends_at.astimezone().replace(microsecond=0, tzinfo=None)
                )
        label.setText(progress_text)
        set_tone(label, progress_tone)

    def update_drop(self, drop: TimedDrop) -> None:
        label = self._drops.get(drop.id)
        if label is None:
            return
        self.update_progress(drop, label)


def proxy_validate(entry: PlaceholderEntry, settings: Settings) -> bool:
    raw_url = entry.get().strip()
    entry.replace(raw_url)
    try:
        url = URL(raw_url)
        valid = url.host is not None and url.port is not None
    except ValueError:
        # yarl raises this for malformed URLs, like a non-numeric port
        valid = False
    if not valid:
        entry.clear()
        url = URL()
    settings.proxy = url
    return valid


class _SettingsWidgets(TypedDict):
    tray: QCheckBox
    autostart: QCheckBox
    dark_mode: QCheckBox
    language: SelectCombobox
    priority_mode: SelectCombobox
    tray_notifications: QCheckBox
    enable_badges_emotes: QCheckBox
    available_drops_check: QCheckBox


class SettingsPanel:
    AUTOSTART_NAME: str = "TwitchDropsMiner"
    AUTOSTART_KEY: str = "HKCU/Software/Microsoft/Windows/CurrentVersion/Run"

    @cached_property
    def PRIORITY_MODES(self) -> dict[PriorityMode, str]:
        # NOTE: Translation calls have to be deferred here,
        # to allow changing the language before the settings panel is initialized.
        return {
            PriorityMode.PRIORITY_ONLY: _("gui", "settings", "priority_modes", "priority_only"),
            PriorityMode.ENDING_SOONEST: _("gui", "settings", "priority_modes", "ending_soonest"),
            PriorityMode.LOW_AVBL_FIRST: _(
                "gui", "settings", "priority_modes", "low_availability"
            ),
        }

    def __init__(self, manager: GUIManager, master: QWidget):
        self._manager = manager
        self._settings: Settings = manager._twitch.settings
        priority_mode = self._settings.priority_mode
        if priority_mode not in self.PRIORITY_MODES:
            priority_mode = PriorityMode.PRIORITY_ONLY
            self._settings.priority_mode = priority_mode
        self._game_names: set[str] = set()
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        center = Qt.AlignmentFlag.AlignCenter
        # use a widget to center the content within the tab
        outer_layout = QGridLayout(master)
        outer_layout.setRowStretch(0, 1)
        outer_layout.setRowStretch(2, 1)
        outer_layout.setColumnStretch(0, 1)
        outer_layout.setColumnStretch(2, 1)
        center_frame = QWidget(master)
        outer_layout.addWidget(center_frame, 1, 1)
        center_layout = QGridLayout(center_frame)
        center_layout.setContentsMargins(0, 0, 0, 0)

        # General section
        general_frame, general_layout = group_box(
            center_frame, _("gui", "settings", "general", "name")
        )
        center_layout.addWidget(general_frame, 0, 0)

        # language row
        language_layout = QHBoxLayout()
        general_layout.addLayout(language_layout, 0, 0, center)
        language_layout.addWidget(QLabel("Language 🌐 (requires restart): ", general_frame))
        language = SelectCombobox(
            general_frame,
            values=list(_.languages),
            current=_.current,
            command=lambda value: setattr(self._settings, "language", value),
        )
        language_layout.addWidget(language)

        # checkboxes
        checkboxes_layout = QGridLayout()
        general_layout.addLayout(checkboxes_layout, 1, 0, center)

        def add_checkbox(
            grid: QGridLayout,
            parent: QWidget,
            text: str,
            checked: bool,
            command: abc.Callable[[], Any],
        ) -> QCheckBox:
            row = grid.rowCount()
            grid.addWidget(QLabel(text, parent), row, 0, right)
            checkbox = QCheckBox(parent)
            checkbox.setChecked(checked)
            # NOTE: 'clicked' fires only for user interactions, not for setChecked calls
            checkbox.clicked.connect(lambda: command())
            grid.addWidget(checkbox, row, 1, left)
            return checkbox

        autostart = add_checkbox(
            checkboxes_layout,
            general_frame,
            _("gui", "settings", "general", "autostart"),
            False,
            self.update_autostart,
        )
        # NOTE: On macOS, the tray options aren't shown, but still hold their values
        tray = QCheckBox()
        tray.setChecked(bool(self._settings.autostart_tray))
        tray_notifications = QCheckBox()
        tray_notifications.setChecked(bool(self._settings.tray_notifications))
        if sys.platform != "darwin":
            tray = add_checkbox(
                checkboxes_layout,
                general_frame,
                _("gui", "settings", "general", "tray"),
                bool(self._settings.autostart_tray),
                self.update_autostart,
            )
            tray_notifications = add_checkbox(
                checkboxes_layout,
                general_frame,
                _("gui", "settings", "general", "tray_notifications"),
                bool(self._settings.tray_notifications),
                lambda: setattr(
                    self._settings,
                    "tray_notifications",
                    self._widgets["tray_notifications"].isChecked(),
                ),
            )
        dark_mode = add_checkbox(
            checkboxes_layout,
            general_frame,
            _("gui", "settings", "general", "dark_mode"),
            bool(self._settings.dark_mode),
            self.update_dark_mode,
        )
        row = checkboxes_layout.rowCount()
        checkboxes_layout.addWidget(
            QLabel(_("gui", "settings", "general", "priority_mode"), general_frame), row, 0, right
        )
        priority_mode_box = SelectCombobox(
            general_frame,
            values=list(self.PRIORITY_MODES.values()),
            current=self.PRIORITY_MODES[priority_mode],
            command=self.priority_mode,
        )
        checkboxes_layout.addWidget(priority_mode_box, row, 1, left)
        self._widgets: _SettingsWidgets = {
            "tray": tray,
            "language": language,
            "autostart": autostart,
            "dark_mode": dark_mode,
            "priority_mode": priority_mode_box,
            "tray_notifications": tray_notifications,
            # filled below
            "enable_badges_emotes": QCheckBox(),
            "available_drops_check": QCheckBox(),
        }
        autostart.setChecked(self._query_autostart())

        # proxy
        proxy_layout = QVBoxLayout()
        general_layout.addLayout(proxy_layout, 2, 0, center)
        proxy_layout.addWidget(
            QLabel(_("gui", "settings", "general", "proxy"), general_frame), 0, center
        )
        self._proxy = PlaceholderEntry(
            general_frame,
            width=37,
            prefill="http://",
            text=str(self._settings.proxy),
            placeholder="http://username:password@address:port",
        )
        self._proxy.editingFinished.connect(
            partial(proxy_validate, self._proxy, self._settings)
        )
        proxy_layout.addWidget(self._proxy)

        # Advanced section
        advanced_frame, advanced_layout = group_box(
            center_frame, _("gui", "settings", "advanced", "name")
        )
        center_layout.addWidget(advanced_frame, 1, 0)
        advanced_center = QGridLayout()
        advanced_layout.addLayout(advanced_center, 0, 0, center)

        # Warning message
        warning = QLabel(_("gui", "settings", "advanced", "warning"), advanced_frame)
        warning.setAlignment(center)
        set_tone(warning, "red")
        advanced_center.addWidget(warning, 0, 0, 1, 2, center)
        warning_text = QLabel(_("gui", "settings", "advanced", "warning_text"), advanced_frame)
        warning_text.setAlignment(center)
        set_tone(warning_text, "yellow")
        advanced_center.addWidget(warning_text, 1, 0, 1, 2, center)
        # Toggles for badges and emotes, and available drops check
        self._widgets["enable_badges_emotes"] = add_checkbox(
            advanced_center,
            advanced_frame,
            _("gui", "settings", "advanced", "enable_badges_emotes"),
            bool(self._settings.enable_badges_emotes),
            lambda: setattr(
                self._settings,
                "enable_badges_emotes",
                self._widgets["enable_badges_emotes"].isChecked(),
            ),
        )
        self._widgets["available_drops_check"] = add_checkbox(
            advanced_center,
            advanced_frame,
            _("gui", "settings", "advanced", "available_drops_check"),
            bool(self._settings.available_drops_check),
            lambda: setattr(
                self._settings,
                "available_drops_check",
                self._widgets["available_drops_check"].isChecked(),
            ),
        )

        def large_button(parent: QWidget, text: str, scale: float = 1.2) -> QPushButton:
            button = QPushButton(text, parent)
            font = button.font()
            font.setPointSizeF(font.pointSizeF() * scale)
            button.setFont(font)
            button.setMinimumWidth(char_width(button, 2) + 8)
            button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
            return button

        # Priority section
        priority_frame, priority_layout = group_box(
            center_frame, _("gui", "settings", "priority")
        )
        center_layout.addWidget(priority_frame, 0, 1, 2, 1)
        self._priority_entry = PlaceholderCombobox(
            priority_frame, placeholder=_("gui", "settings", "game_name"), width=30
        )
        priority_layout.addWidget(self._priority_entry, 0, 0)
        priority_layout.setColumnStretch(0, 1)
        add_button = large_button(priority_frame, "➕")
        add_button.clicked.connect(lambda: self.priority_add())
        priority_layout.addWidget(add_button, 0, 1)
        self._priority_list = QListWidget(priority_frame)
        self._priority_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._priority_list.addItems(self._settings.priority)
        priority_layout.addWidget(self._priority_list, 1, 0, 5, 1)
        weight_scale: int = 5
        moves: list[tuple[str, int, int]] = [
            ("⇈", MAX_INT, 1),  # Move to top
            ("↑", 1, weight_scale),  # Move up
            ("↓", -1, weight_scale),  # Move down
            ("⇊", -MAX_INT, 1),  # Move to bottom
        ]
        for irow, (text, amount, weight) in enumerate(moves, start=1):
            move_button = large_button(priority_frame, text, 1.6)
            move_button.clicked.connect(partial(lambda amount: self.priority_move(amount), amount))
            priority_layout.addWidget(move_button, irow, 1)
            priority_layout.setRowStretch(irow, weight)
        delete_button = large_button(priority_frame, "❌")
        delete_button.clicked.connect(lambda: self.priority_delete())
        priority_layout.addWidget(delete_button, 5, 1)
        priority_layout.setRowStretch(5, 1)

        # Exclude section
        exclude_frame, exclude_layout = group_box(center_frame, _("gui", "settings", "exclude"))
        center_layout.addWidget(exclude_frame, 0, 2, 2, 1)
        self._exclude_entry = PlaceholderCombobox(
            exclude_frame, placeholder=_("gui", "settings", "game_name"), width=26
        )
        exclude_layout.addWidget(self._exclude_entry, 0, 0)
        exclude_layout.setColumnStretch(0, 1)
        add_button = large_button(exclude_frame, "➕")
        add_button.clicked.connect(lambda: self.exclude_add())
        exclude_layout.addWidget(add_button, 0, 1)
        self._exclude_list = QListWidget(exclude_frame)
        self._exclude_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        exclude_layout.addWidget(self._exclude_list, 1, 0, 1, 2)
        exclude_layout.setRowStretch(1, 1)
        # insert them alphabetically
        self._exclude_list.addItems(sorted(self._settings.exclude))
        delete_button = large_button(exclude_frame, "❌")
        delete_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        delete_button.clicked.connect(lambda: self.exclude_delete())
        exclude_layout.addWidget(delete_button, 2, 0, 1, 2)

        # Reload button
        reload_layout = QHBoxLayout()
        center_layout.addLayout(reload_layout, 2, 0, 1, 3, center)
        reload_layout.addWidget(QLabel(_("gui", "settings", "reload_text"), center_frame))
        reload_button = QPushButton(_("gui", "settings", "reload"), center_frame)
        reload_state = self._manager._twitch.state_change(State.INVENTORY_FETCH)
        reload_button.clicked.connect(lambda: reload_state())
        reload_layout.addWidget(reload_button)

    def clear_selection(self) -> None:
        self._priority_list.clearSelection()
        self._exclude_list.clearSelection()

    def update_dark_mode(self) -> None:
        self._settings.dark_mode = self._widgets["dark_mode"].isChecked()
        self._manager.apply_theme(self._settings.dark_mode)

    def _get_self_path(self) -> str:
        # NOTE: we need double quotes in case the path contains spaces
        return f'"{SELF_PATH.resolve()!s}"'

    def _get_autostart_path(self) -> str:
        flags: list[str] = []
        # if applicable, include the current logging level as well
        for lvl_idx, lvl_value in LOGGING_LEVELS.items():
            if lvl_value == self._settings.logging_level:
                if lvl_idx > 0:
                    flags.append(f"-{'v' * lvl_idx}")
                break
        if self._widgets["tray"].isChecked():
            flags.append("--tray")
        if not IS_PACKAGED:
            # non-packaged autostart has to be done through the venv path pythonw
            return f"\"{SCRIPTS_PATH / 'pythonw'!s}\" {self._get_self_path()} {' '.join(flags)}"
        return f"{self._get_self_path()} {' '.join(flags)}"

    def _get_linux_autostart_filepath(self) -> Path:
        autostart_folder: Path = Path("~/.config/autostart").expanduser()
        if (config_home := os.environ.get("XDG_CONFIG_HOME")) is not None:
            config_autostart: Path = Path(config_home, "autostart").expanduser()
            if config_autostart.exists():
                autostart_folder = config_autostart
        return autostart_folder / f"{self.AUTOSTART_NAME}.desktop"

    def _get_mac_autostart_filepath(self) -> Path:
        return Path(
            Path.home(), f"Library/LaunchAgents/com.devilxd.{self.AUTOSTART_NAME.lower()}.plist"
        )

    def _query_autostart(self) -> bool:
        if sys.platform == "win32":
            with RegistryKey(self.AUTOSTART_KEY, read_only=True) as key:
                try:
                    value_type, value = key.get(self.AUTOSTART_NAME)
                except ValueNotFound:
                    return False
                # TODO: Consider deleting the old value to avoid autostart errors
                return (
                    value_type is ValueType.REG_SZ
                    and self._get_self_path() in value
                )
        elif sys.platform == "linux":
            autostart_file: Path = self._get_linux_autostart_filepath()
            if not autostart_file.exists():
                return False
            with autostart_file.open('r', encoding="utf8") as file:
                # TODO: Consider deleting the old file to avoid autostart errors
                return self._get_self_path() in file.read()
        elif sys.platform == "darwin":
            plist_file = self._get_mac_autostart_filepath()
            if not plist_file.exists():
                return False
            with plist_file.open('r', encoding="utf8") as file:
                return str(SELF_PATH.resolve()) in file.read()
        return False

    def update_autostart(self) -> None:
        enabled = self._widgets["autostart"].isChecked()
        self._settings.autostart_tray = self._widgets["tray"].isChecked()
        if sys.platform == "win32":
            if enabled:
                with RegistryKey(self.AUTOSTART_KEY) as key:
                    key.set(
                        self.AUTOSTART_NAME,
                        ValueType.REG_SZ,
                        self._get_autostart_path(),
                    )
            else:
                with RegistryKey(self.AUTOSTART_KEY) as key:
                    key.delete(self.AUTOSTART_NAME, silent=True)
        elif sys.platform == "linux":
            autostart_file: Path = self._get_linux_autostart_filepath()
            if enabled:
                file_contents: str = dedent(
                    f"""
                    [Desktop Entry]
                    Type=Application
                    Name=Twitch Drops Miner
                    Comment=Mine timed drops on Twitch
                    Exec=sh -c '{self._get_autostart_path()}'
                    """
                )
                # the autostart folder doesn't have to exist yet
                autostart_file.parent.mkdir(parents=True, exist_ok=True)
                with autostart_file.open('w', encoding="utf8") as file:
                    file.write(file_contents)
            else:
                autostart_file.unlink(missing_ok=True)
        elif sys.platform == "darwin":
            plist_file = self._get_mac_autostart_filepath()

            if enabled:
                command_parts = shlex.split(self._get_autostart_path())
                plist_data = {
                    "Label": f"com.devilxd.{self.AUTOSTART_NAME.lower()}",
                    "ProgramArguments": command_parts,
                    "RunAtLoad": True,
                }
                plist_file.parent.mkdir(parents=True, exist_ok=True)
                with plist_file.open("wb") as file:
                    plistlib.dump(plist_data, file)
            else:
                plist_file.unlink(missing_ok=True)

    def update_excluded_choices(self) -> None:
        self._exclude_entry.set_values(sorted(self._game_names.difference(self._settings.exclude)))

    def update_priority_choices(self) -> None:
        self._priority_entry.set_values(
            sorted(self._game_names.difference(self._settings.priority))
        )

    def set_games(self, games: set[Game]) -> None:
        self._game_names.update(game.name for game in games)
        self.update_excluded_choices()
        self.update_priority_choices()

    @staticmethod
    def _select_only(listbox: QListWidget, idx: int) -> None:
        listbox.clearSelection()
        listbox.setCurrentRow(idx)
        if (item := listbox.item(idx)) is not None:
            listbox.scrollToItem(item)

    def priority_add(self) -> None:
        game_name: str = self._priority_entry.get()
        if not game_name:
            # prevent adding empty strings
            return
        self._priority_entry.clear_text()
        # add it preventing duplicates
        try:
            existing_idx: int = self._settings.priority.index(game_name)
        except ValueError:
            # not there, add it
            self._priority_list.addItem(game_name)
            self._priority_list.scrollToBottom()
            self._settings.priority.append(game_name)
            self._settings.alter()
            self.update_priority_choices()
        else:
            # already there, select only this item
            self._select_only(self._priority_list, existing_idx)

    def _priority_idx(self) -> int | None:
        selection = self._priority_list.selectedIndexes()
        if not selection:
            return None
        return selection[0].row()

    def priority_move(self, amount: int) -> None:
        # amount > 0 = up, amount < 0 = down
        idx: int | None = self._priority_idx()
        max_idx: int = self._priority_list.count() - 1
        if (
            idx is None
            or amount == 0
            or amount > 0 and idx == 0
            or amount < 0 and idx == max_idx
        ):
            return
        insert_idx: int = idx - amount
        if insert_idx <= 0:
            insert_idx = 0
        elif insert_idx >= max_idx:
            insert_idx = max_idx

        item = self._priority_list.takeItem(idx)
        assert item is not None
        self._priority_list.insertItem(insert_idx, item)
        # reselect the item and scroll the list if needed
        self._select_only(self._priority_list, insert_idx)
        # update the underlying settings list too
        game_name = self._settings.priority.pop(idx)
        self._settings.priority.insert(insert_idx, game_name)
        self._settings.alter()

    def priority_delete(self) -> None:
        idx: int | None = self._priority_idx()
        if idx is None:
            return
        self._priority_list.takeItem(idx)
        del self._settings.priority[idx]
        self._settings.alter()
        self.update_priority_choices()

    def priority_mode(self, mode_name: str) -> None:
        for value, name in self.PRIORITY_MODES.items():
            if mode_name == name:
                self._settings.priority_mode = value
                break

    def _exclude_items(self) -> list[str]:
        return [
            item.text()
            for i in range(self._exclude_list.count())
            if (item := self._exclude_list.item(i)) is not None
        ]

    def exclude_add(self) -> None:
        game_name: str = self._exclude_entry.get()
        if not game_name:
            # prevent adding empty strings
            return
        self._exclude_entry.clear_text()
        if game_name not in self._settings.exclude:
            self._settings.exclude.add(game_name)
            self._settings.alter()
            self.update_excluded_choices()
            # insert it alphabetically
            for i, item in enumerate(self._exclude_items()):
                if game_name < item:
                    self._exclude_list.insertItem(i, game_name)
                    if (list_item := self._exclude_list.item(i)) is not None:
                        self._exclude_list.scrollToItem(list_item)
                    break
            else:
                self._exclude_list.addItem(game_name)
                self._exclude_list.scrollToBottom()
        else:
            # it was already there, select only this item
            try:
                existing_idx = self._exclude_items().index(game_name)
            except ValueError:
                # something went horribly wrong and it's not there after all - just return
                return
            self._select_only(self._exclude_list, existing_idx)

    def exclude_delete(self) -> None:
        selection = self._exclude_list.selectedIndexes()
        if not selection:
            return None
        idx: int = selection[0].row()
        list_item = self._exclude_list.item(idx)
        if list_item is None:
            return None
        item: str = list_item.text()
        if item in self._settings.exclude:
            self._exclude_list.takeItem(idx)
            self._settings.exclude.discard(item)
            self._settings.alter()
            self.update_excluded_choices()


class HelpTab:
    WIDTH = 800

    def __init__(self, manager: GUIManager, master: QWidget):
        self._twitch = manager._twitch
        outer_layout = QGridLayout(master)
        outer_layout.setRowStretch(0, 1)
        outer_layout.setRowStretch(2, 1)
        outer_layout.setColumnStretch(0, 1)
        outer_layout.setColumnStretch(2, 1)
        # use a widget to center the content within the tab
        center_frame = QWidget(master)
        center_frame.setMaximumWidth(self.WIDTH + 40)
        outer_layout.addWidget(center_frame, 1, 1)
        center_layout = QVBoxLayout(center_frame)
        center_layout.setContentsMargins(0, 0, 0, 0)
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop
        top_left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop

        def wrapped(parent: QWidget, text: str) -> QLabel:
            label = QLabel(text, parent)
            label.setWordWrap(True)
            label.setMaximumWidth(self.WIDTH)
            return label

        # About
        about, about_layout = group_box(center_frame, "About")
        center_layout.addWidget(about)
        about_layout.setColumnStretch(1, 1)
        # About - created by
        about_layout.addWidget(QLabel("Application created by: ", about), 0, 0, right)
        about_layout.addWidget(
            LinkLabel(about, link="https://github.com/DevilXD", text="DevilXD"), 0, 1, top_left
        )
        # About - repo link
        about_layout.addWidget(QLabel("Repository: ", about), 1, 0, right)
        about_layout.addWidget(
            LinkLabel(
                about,
                link="https://github.com/DevilXD/TwitchDropsMiner",
                text="https://github.com/DevilXD/TwitchDropsMiner",
            ),
            1, 1, top_left,
        )
        # About - donate
        separator = QFrame(about)
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        about_layout.addWidget(separator, 2, 0, 1, 2)
        about_layout.addWidget(QLabel("Donate: ", about), 3, 0, right)
        donate = LinkLabel(
            about,
            link="https://www.buymeacoffee.com/DevilXD",
            text=(
                "If you like the application and found it useful, "
                "please consider donating a small amount of money to support me. Thank you!"
            ),
        )
        donate.setWordWrap(True)
        about_layout.addWidget(donate, 3, 1)
        # Useful links
        links, links_layout = group_box(center_frame, _("gui", "help", "links", "name"))
        center_layout.addWidget(links)
        links_layout.addWidget(
            LinkLabel(
                links,
                link="https://www.twitch.tv/drops/inventory",
                text=_("gui", "help", "links", "inventory"),
            ),
            0, 0, top_left,
        )
        links_layout.addWidget(
            LinkLabel(
                links,
                link="https://www.twitch.tv/drops/campaigns",
                text=_("gui", "help", "links", "campaigns"),
            ),
            1, 0, top_left,
        )
        # How It Works
        howitworks, howitworks_layout = group_box(
            center_frame, _("gui", "help", "how_it_works")
        )
        center_layout.addWidget(howitworks)
        howitworks_layout.addWidget(wrapped(howitworks, _("gui", "help", "how_it_works_text")))
        getstarted, getstarted_layout = group_box(
            center_frame, _("gui", "help", "getting_started")
        )
        center_layout.addWidget(getstarted)
        getstarted_layout.addWidget(
            wrapped(getstarted, _("gui", "help", "getting_started_text"))
        )

        # Invalidate button
        invalidate_layout = QHBoxLayout()
        outer_layout.addLayout(invalidate_layout, 3, 0, 1, 3)
        invalidate_layout.addStretch(1)
        invalidate_layout.addWidget(QLabel(_("gui", "help", "invalidate", "text"), master))
        self._invalidate_button = QPushButton(_("gui", "help", "invalidate", "button"), master)
        self._invalidate_button.setEnabled(False)
        self._invalidate_button.clicked.connect(lambda: self.invalidate_token())
        invalidate_layout.addWidget(self._invalidate_button)

    def set_invalidate_enabled(self, enabled: bool) -> None:
        self._invalidate_button.setEnabled(enabled)

    def invalidate_token(self) -> None:
        # sync to async bridge
        asyncio.create_task(task_wrapper(self._invalidate_token)())

    async def _invalidate_token(self) -> None:
        auth_state = await self._twitch.get_auth()
        async with self._twitch.request(
            "POST",
            "https://id.twitch.tv/oauth2/revoke",
            data={
                "client_id": self._twitch._client_type.CLIENT_ID,
                "token": auth_state.access_token,
            }
        ) as response:
            if response.status == 200:
                auth_state.invalidate(delete_cookies=True)
            else:
                logger.error(f"Failed to invalidate the auth token: {response.status}")
        self._twitch.change_state(State.RESTART)


##########################################
# GUI DEFINITION END / GUI MANAGER START #
##########################################


def dark_palette() -> QPalette:
    bg = QColor("#1e1e1e")
    fg = QColor("#e6e6e6")
    muted = QColor("#7f7f7f")
    surface = QColor("#252525")
    fieldbg = QColor("#2b2b2b")
    border = QColor("#3c3c3c")
    roles = QPalette.ColorRole
    palette = QPalette()
    palette.setColor(roles.Window, bg)
    palette.setColor(roles.WindowText, fg)
    palette.setColor(roles.Base, surface)
    palette.setColor(roles.AlternateBase, fieldbg)
    palette.setColor(roles.ToolTipBase, fieldbg)
    palette.setColor(roles.ToolTipText, fg)
    palette.setColor(roles.PlaceholderText, QColor("#8c8c8c"))
    palette.setColor(roles.Text, fg)
    palette.setColor(roles.Button, fieldbg)
    palette.setColor(roles.ButtonText, fg)
    palette.setColor(roles.BrightText, QColor("#ff6b6b"))
    palette.setColor(roles.Light, QColor("#4a4a4a"))
    palette.setColor(roles.Midlight, border)
    palette.setColor(roles.Mid, QColor("#333333"))
    palette.setColor(roles.Dark, QColor("#151515"))
    palette.setColor(roles.Shadow, QColor("#000000"))
    palette.setColor(roles.Highlight, QColor("#2a62a8"))
    palette.setColor(roles.HighlightedText, QColor("#ffffff"))
    palette.setColor(roles.Link, QColor("#4ea3ff"))
    palette.setColor(roles.LinkVisited, QColor("#b48eff"))
    disabled = QPalette.ColorGroup.Disabled
    for role in (roles.WindowText, roles.Text, roles.ButtonText, roles.HighlightedText):
        palette.setColor(disabled, role, muted)
    palette.setColor(disabled, roles.Base, bg)
    palette.setColor(disabled, roles.Button, bg)
    return palette


class GUIManager:
    POLL_INTERVAL = 0.05

    def __init__(self, twitch: Twitch):
        self._twitch: Twitch = twitch
        self._poll_task: asyncio.Task[NoReturn] | None = None
        self._close_requested = asyncio.Event()
        # NOTE: main.py creates the application early on, to show any startup errors
        if (app := QApplication.instance()) is None:
            app = QApplication([sys.argv[0]])
        self._app: QApplication = cast(QApplication, app)
        # the window can be hidden in the tray - don't let Qt decide when to quit
        self._app.setQuitOnLastWindowClosed(False)
        # remember the native look, to be able to restore it when leaving the dark mode
        self._orig_style_name: str = self._app.style().name()
        self._orig_palette: QPalette = QPalette(self._app.palette())
        self._window = window = _MainWindow(self)
        window.setWindowTitle(WINDOW_TITLE)
        window.setWindowIcon(QIcon(str(resource_path("icons/pickaxe.ico"))))
        # pressing ESC unfocuses selection
        QShortcut(QKeySequence(Qt.Key.Key_Escape), window).activated.connect(self.unfocus)
        # Image cache for displaying images
        self._cache = ImageCache(self)

        # Notebook
        self.tabs = Notebook(self, window)
        # Tray icon - the minimize button is placed in the corner of the tab bar
        self.tray = TrayIcon(self, self.tabs.widget)
        # Main tab
        main_frame = QWidget()
        main_layout = QGridLayout(main_frame)
        main_layout.setContentsMargins(8, 8, 8, 8)
        self.tabs.add_tab(main_frame, name=_("gui", "tabs", "main"))
        self.status = StatusBar(self, main_frame, main_layout)
        self.websockets = WebsocketStatus(self, main_frame, main_layout)
        self.login = LoginForm(self, main_frame, main_layout)
        self.progress = CampaignProgress(self, main_frame, main_layout)
        self.output = ConsoleOutput(self, main_frame, main_layout)
        self.channels = ChannelList(self, main_frame, main_layout)
        # Inventory tab
        inv_frame = QWidget()
        self.inv = InventoryOverview(self, inv_frame)
        self.tabs.add_tab(inv_frame, name=_("gui", "tabs", "inventory"))
        # Settings tab
        settings_frame = QWidget()
        self.settings = SettingsPanel(self, settings_frame)
        self.tabs.add_tab(settings_frame, name=_("gui", "tabs", "settings"))
        # Help tab
        help_frame = QWidget()
        self.help = HelpTab(self, help_frame)
        self.tabs.add_tab(help_frame, name=_("gui", "tabs", "help"))
        window.resize(window.sizeHint())
        # register logging handler
        self._handler = _GUIOutputHandler(self)
        self._handler.setFormatter(OUTPUT_FORMATTER)
        logger = logging.getLogger("TwitchDrops")
        logger.addHandler(self._handler)
        if (logging_level := logger.getEffectiveLevel()) < logging.ERROR:
            self.print(f"Logging level: {logging.getLevelName(logging_level)}")
        # gracefully handle the system shutdown or logout closing the application
        self._app.commitDataRequest.connect(self._session_end)
        self._app.aboutToQuit.connect(lambda: self.close())
        if sys.platform == "win32":
            # This ensures Windows waits for the closing sequence when shutting down,
            # even if the window is hidden in the tray.
            ctypes.windll.user32.ShutdownBlockReasonCreate(
                int(window.winId()), ctypes.c_wchar_p(_("gui", "status", "exiting"))
            )
            # DEV NOTE: use this to remove the reason in the future
            # ctypes.windll.user32.ShutdownBlockReasonDestroy(int(window.winId()))
        self.apply_theme(self._twitch.settings.dark_mode)
        # stay hidden in tray if needed, otherwise show the window when everything's ready
        if self._twitch.settings.tray and sys.platform != "darwin" and self.tray.available():
            self.tray.minimize()
        else:
            window.show()

    def _session_end(self, session_manager: QSessionManager) -> None:
        if sys.platform == "win32" and session_manager.allowsInteraction():
            # Ask Windows to wait, so that the closing sequence can finish and save everything.
            # The shutdown block reason set above is shown to the user meanwhile.
            session_manager.cancel()
        self.close()

    @property
    def running(self) -> bool:
        return self._poll_task is not None

    @property
    def close_requested(self) -> bool:
        return self._close_requested.is_set()

    async def wait_until_closed(self):
        # wait until the user closes the window
        await self._close_requested.wait()

    async def coro_unless_closed(self, coro: abc.Awaitable[_T]) -> _T:
        # In Python 3.11, we need to explicitly wrap awaitables
        tasks = [asyncio.ensure_future(coro), asyncio.ensure_future(self._close_requested.wait())]
        done: set[asyncio.Task[Any]]
        try:
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # NOTE: asyncio.wait doesn't cancel the tasks if we get cancelled ourselves,
            # so make sure none of them are left behind. Cancelling done tasks is a no-op.
            for task in tasks:
                task.cancel()
        if self._close_requested.is_set():
            raise ExitRequest()
        return await next(iter(done))

    def prevent_close(self):
        self._close_requested.clear()

    def start(self):
        if self._poll_task is None:
            self._poll_task = asyncio.create_task(self._poll())

    def stop(self):
        self.progress.stop_timer()
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None

    async def _poll(self):
        """
        This runs the Qt event processing via asyncio instead of calling QApplication.exec.
        0.05s gives good responsiveness with a low CPU usage.
        Not ideal, but the simplest way to avoid threads, thread safety,
        loop.call_soon_threadsafe, futures and all of that.
        """
        process_events = self._app.processEvents
        send_posted_events = QCoreApplication.sendPostedEvents
        deferred_delete = QEvent.Type.DeferredDelete.value
        while True:
            process_events()
            # processEvents doesn't handle deleteLater calls, so flush them here
            send_posted_events(None, deferred_delete)
            await asyncio.sleep(self.POLL_INTERVAL)

    def close(self, *args) -> int:
        """
        Requests the GUI application to close.
        The window itself will be closed in the closing sequence later.
        """
        self._close_requested.set()
        # notify client we're supposed to close
        self._twitch.close()
        return 0

    def close_window(self):
        """
        Closes the window. Invalidates the logger.
        """
        self.tray.stop()
        logging.getLogger("TwitchDrops").removeHandler(self._handler)
        self._window.allow_close = True
        self._window.close()
        # let the window disappear, since the event processing has already been stopped
        self._app.processEvents()

    def clear_focus(self):
        if (widget := self._app.focusWidget()) is not None:
            widget.clearFocus()

    def unfocus(self):
        # support pressing ESC to unfocus
        self.clear_focus()
        self.channels.clear_selection()
        self.settings.clear_selection()

    # these are here to interface with underlaying GUI components
    def save(self, *, force: bool = False) -> None:
        self._cache.save(force=force)

    def grab_attention(self, *, sound: bool = True):
        self.tray.restore()
        self._window.activateWindow()
        if sound:
            QApplication.beep()

    def set_games(self, games: set[Game]) -> None:
        self.settings.set_games(games)

    def display_drop(
        self, drop: TimedDrop, *, countdown: bool = True, subone: bool = False
    ) -> None:
        self.progress.display(drop, countdown=countdown, subone=subone)  # main tab
        # inventory overview is updated from within drops themselves via change events
        self.tray.update_title(drop)  # tray

    def clear_drop(self):
        self.progress.display(None)
        self.tray.update_title(None)

    def print(self, message: str):
        # print to our custom output
        self.output.print(message)

    def apply_theme(self, dark: bool) -> None:
        """
        Switches between the native look (light) and a dark palette.
        """
        app = self._app
        style_hints = QGuiApplication.styleHints()
        if dark:
            # Let the platform know about the dark mode, so that it can adjust things like
            # the window's title bar. Fusion with a dark palette makes it look the same everywhere.
            style_hints.setColorScheme(Qt.ColorScheme.Dark)
            if app.style().name().lower() != "fusion":
                app.setStyle(QStyleFactory.create("Fusion"))
            app.setPalette(dark_palette())
        else:
            style_hints.setColorScheme(Qt.ColorScheme.Light)
            if app.style().name().lower() != self._orig_style_name.lower():
                style: QStyle | None = QStyleFactory.create(self._orig_style_name)
                if style is not None:
                    app.setStyle(style)
            app.setPalette(self._orig_palette)
        # Status colors depend on the palette
        for widget in self._window.findChildren(QWidget):
            if widget.property("tone"):
                apply_tone(widget)
        self.channels.apply_theme()


###################
# GUI MANAGER END #
###################


if __name__ == "__main__":
    # Everything below is for debug purposes only
    import aiohttp
    from types import SimpleNamespace

    class StrNamespace(SimpleNamespace):
        __hash__ = object.__hash__  # type: ignore

        def __str__(self):
            if hasattr(self, "_str__"):
                return self._str__(self)
            return super().__str__()

    class HashNamespace(SimpleNamespace):
        __hash__ = object.__hash__  # type: ignore

    def create_game(id: int, name: str):
        return StrNamespace(name=name, id=id, _str__=lambda s: s.name)

    iid = 0

    def create_channel(
        name: str,
        status: int,
        game: str | None,
        drops: bool,
        viewers: int,
        acl_based: bool,
    ):
        # status: 0 -> OFFLINE, 1 -> PENDING_ONLINE, 2 -> ONLINE
        if status == 1:
            status = False
            pending = True
        else:
            pending = False
        if game is not None:
            game_obj: StrNamespace | None = create_game(0, game)
        else:
            game_obj = None
        global iid
        return SimpleNamespace(
            name=name,
            iid=(iid := iid + 1),
            online=bool(status),
            pending_online=pending,
            game=game_obj,
            drops_enabled=drops,
            viewers=viewers,
            acl_based=acl_based,
        )

    def create_drop(
        campaign_name: str,
        game_name: str,
        rewards: list[str],
        claimed_drops: int,
        total_drops: int,
        current_minutes: int,
        total_minutes: int,
    ):
        cd = claimed_drops
        td = total_drops
        cm = current_minutes
        tm = total_minutes
        ref_stamp = datetime.now(timezone.utc)
        drop_image_url = (
            "https://static-cdn.jtvnw.net/twitch-quests-assets/"
            "REWARD/e0ede26e-b071-47f0-af5f-b80b26fa9fb4.png"
        )
        campaign_image_url = "https://static-cdn.jtvnw.net/ttv-boxart/515025-120x160.jpg"
        benefits = [SimpleNamespace(name=name, image_url=drop_image_url) for name in rewards]
        mock = SimpleNamespace(
            id="0",
            campaign=HashNamespace(
                name=campaign_name,
                id="campaign",
                game=create_game(0, game_name),
                expired=False,
                active=False,
                upcoming=True,
                eligible=False,
                finished=False,
                link_url="https://google.com",
                image_url=campaign_image_url,
                allowed_channels=[],
                starts_at=ref_stamp,
                ends_at=ref_stamp + timedelta(days=7),
                timed_drops={},
                claimed_drops=cd,
                total_drops=td,
                required_minutes=tm,
                remaining_drops=td - cd,
                progress=(cd * tm + cm) / (td * tm),
                remaining_minutes=(td - cd) * tm - cm,
            ),
            image_url=drop_image_url,
            can_claim=False,
            can_earn=lambda: False,
            is_claimed=False,
            preconditions=True,
            benefits=benefits,
            rewards_text=lambda: ', '.join(b.name for b in benefits),
            starts_at=ref_stamp + timedelta(seconds=2),
            ends_at=ref_stamp + timedelta(days=7) - timedelta(seconds=2),
            progress=cm/tm,
            current_minutes=cm,
            required_minutes=tm,
            remaining_minutes=tm-cm,
        )
        mock.campaign.timed_drops["0"] = mock
        mock.campaign.drops = mock.campaign.timed_drops.values()
        return mock

    async def main(exit_event: asyncio.Event):
        # Initialize GUI debug
        mock = SimpleNamespace(
            settings=SimpleNamespace(
                tray=False,
                priority=[],
                proxy=URL(),
                dark_mode=False,
                alter=lambda: None,
                language="English",
                autostart_tray=False,
                exclude={"Lit Game"},
                tray_notifications=True,
                enable_badges_emotes=False,
                available_drops_check=False,
                logging_level=LOGGING_LEVELS[0],
                priority_mode=PriorityMode.PRIORITY_ONLY,
            )
        )
        mock.change_state = lambda state: mock.gui.print(f"State change: {state.value}")
        mock.state_change = lambda state: partial(mock.change_state, state)
        mock.request = aiohttp.request
        # _.set_language("Русский")
        gui = GUIManager(mock)  # type: ignore
        mock.gui = gui
        mock.close = gui.stop
        gui.start()
        assert gui._poll_task is not None
        gui._poll_task.add_done_callback(lambda t: exit_event.set())
        # Login form
        gui.login.update("Login required", None)
        # Game selector and settings panel games
        gui.set_games(set([
            create_game(420690, "Lit Game"),
            create_game(123456, "Best Game"),
            create_game(654321, "My Game Very Long Name"),
        ]))
        # Channel list
        gui.channels.display(
            create_channel(
                name="Thomus",
                status=0,
                game=None,
                drops=False,
                viewers=0,
                acl_based=True,
            ),
            add=True,
        )
        channel = create_channel(
            name="Traitus", status=1, game=None, drops=False, viewers=0, acl_based=True
        )
        gui.channels.display(channel, add=True)
        gui.channels.set_watching(channel)
        gui.channels.display(
            create_channel(
                name="Testus",
                status=2,
                game="Best Game",
                drops=True,
                viewers=42,
                acl_based=False,
            ),
            add=True,
        )
        gui.channels.display(
            create_channel(
                name="Livus",
                status=2,
                game="Best Game",
                drops=True,
                viewers=69,
                acl_based=False,
            ),
            add=True,
        )
        gui._app.processEvents()
        gui.channels.get_selection()
        # Inventory overview
        drop = create_drop(
            "Wardrobe Cleaning", "Cleaning Masters", ["Fancy Pants"], 2, 7, 0, 240
        )
        campaign = drop.campaign
        await gui.inv.add_campaign(campaign)

        gui.print("Single-line test message")
        await asyncio.sleep(1)
        gui.print("Multi-line\ntest\nmessage")

        # Tray
        # gui.tray.minimize()
        await asyncio.sleep(2)
        claim_text = (
            f"{campaign.game.name}\n"
            f"{drop.rewards_text()} ({campaign.claimed_drops}/{campaign.total_drops})"
        )
        gui.tray.notify(claim_text, "Mined Drop")

        # Drop progress
        gui.display_drop(drop, countdown=False)
        await asyncio.sleep(3)

        gui.progress.start_timer()
        await asyncio.sleep(5)

        gui.clear_drop()
        await asyncio.sleep(5)

        campaign.can_earn = lambda: True
        gui.inv.update_drop(drop)
        gui.display_drop(drop)
        await asyncio.sleep(10)

        drop.current_minutes = 239
        drop.remaining_minutes = 1
        drop.progress = 239/240
        campaign.remaining_minutes -= 1
        gui.inv.update_drop(drop)
        gui.display_drop(drop)
        await asyncio.sleep(63)

        drop.current_minutes = 240
        drop.remaining_minutes = 0
        drop.progress = 1.0
        campaign.remaining_minutes -= 1
        campaign.progress = 3/7
        campaign.claimed_drops = 3
        campaign.remaining_drops = 4
        gui.inv.update_drop(drop)
        gui.display_drop(drop)

    def main_exit(task: asyncio.Task[None]) -> None:
        if task.exception() is not None:
            exit_event.set()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    exit_event = asyncio.Event()
    main_task = loop.create_task(main(exit_event))
    main_task.add_done_callback(main_exit)
    loop.run_until_complete(exit_event.wait())
    if main_task.done():
        loop.run_until_complete(main_task)
