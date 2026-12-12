from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .messages import tr


@dataclass(frozen=True)
class Field:
    key: str
    label: str


@dataclass(frozen=True)
class Option:
    key: str
    label: str
    active: bool
    recommended: bool = False
    locked: bool = False
    group: str = ""
    fields: tuple[Field, ...] = ()
    requires: str = ""
    forbids: str = ""
    blocked: str = ""

    def available(self, selected: set[str]) -> bool:
        return (not self.requires or self.requires in selected) and (not self.forbids or self.forbids not in selected)


@dataclass(frozen=True)
class Review:
    changes: list[str]
    installation: list[str]
    relaxed: list[str]
    commands: list[str]


@dataclass
class Answers:
    selected: set[str]
    values: dict[str, str] = field(default_factory=dict)
    reason: str = ""
    run_commands: bool = False


Page = tuple[str, list[Option]]
REASON = "reason"
COMMANDS = "commands"


def _marker(option: Option, selected: set[str]) -> str:
    if option.fields:
        return "[✎]"
    checked = option.key in selected
    if option.group:
        return "(●)" if checked else "( )"
    return "[x]" if checked else "[ ]"


def option_text(option: Option, answers: Answers) -> tuple[bool, str]:
    text = f"{_marker(option, answers.selected)} {option.label}"
    if option.fields:
        text += "  " + " / ".join(answers.values.get(item.key, "") for item in option.fields)
    if option.locked:
        return True, text + tr(" · project managed or unavailable")
    if option.fields and not option.available(answers.selected):
        return True, text + " · " + option.blocked
    if option.recommended and not option.active:
        text += tr(" · recommended")
    return False, text


def option_lines(options: list[Option], cursor: int, answers: Answers) -> list[tuple[str, str]]:
    lines = []
    for index, option in enumerate(options):
        focused = index == cursor
        dimmed, text = option_text(option, answers)
        style = ("reverse " if focused else "") + ("fg:ansibrightblack" if dimmed else "")
        lines.append((style, f"{'›' if focused else ' '} {text}"))
        lines.append(("", "\n"))
    return lines[:-1]


def toggle_option(options: list[Option], cursor: int, selected: set[str]) -> None:
    option = options[cursor]
    if option.locked or option.fields:
        return
    if option.group:
        selected.difference_update(item.key for item in options if item.group == option.group)
        selected.add(option.key)
    else:
        selected.symmetric_difference_update((option.key,))


def review_lines(review: Review, rows: list[str], cursor: int, answers: Answers) -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = []

    def section(title: str, items: list[str]) -> None:
        if items:
            lines.append(("bold", title + "\n"))
            lines.extend(("", f"  {item}\n") for item in items)

    section(tr("Changes"), review.changes)
    section(tr("Installation"), review.installation)
    if review.commands:
        focused = rows[cursor] == COMMANDS
        marker = "[x]" if answers.run_commands else "[ ]"
        lines.append(("bold", tr("Commands") + "\n"))
        lines.append(("reverse" if focused else "", f"{'›' if focused else ' '} {marker} {tr('Run project commands in this trusted project')}\n"))
        lines.extend(("", f"      {run}\n") for run in review.commands)
    section(tr("Checks to be relaxed"), review.relaxed)
    if not (review.changes or review.installation or review.commands or review.relaxed):
        lines.append(("", tr("No changes needed.") + "\n"))
    return lines


class Wizard:
    def __init__(self, pages: list[Page], answers: Answers, describe: Callable[[Answers], Review]) -> None:
        self.pages = pages
        self.answers = answers
        self.describe = describe
        self.current = 0
        self.cursors = [0] * (len(pages) + 1)
        self.editing: tuple[Option, int, list[str]] | None = None
        self.notice = ""
        self.review = Review([], [], [], [])

    @property
    def on_review(self) -> bool:
        return self.current == len(self.pages)

    def rows(self) -> list[str]:
        return [*([REASON] if self.review.relaxed else []), *([COMMANDS] if self.review.commands else [])]

    def option(self) -> Option:
        return self.pages[self.current][1][self.cursors[self.current]]

    def title(self) -> str:
        name = tr("Review") if self.on_review else self.pages[self.current][0]
        return tr("Project setup  {0}/{1}  {2}").format(self.current + 1, len(self.pages) + 1, name)

    def listing(self) -> list[tuple[str, str]]:
        if self.on_review:
            return review_lines(self.review, self.rows(), self.cursors[self.current], self.answers)
        return option_lines(self.pages[self.current][1], self.cursors[self.current], self.answers)

    def cursor_line(self) -> int:
        if self.on_review:
            return max(0, len("".join(text for _, text in self.listing()).splitlines()) - 1)
        return self.cursors[self.current]

    def help_text(self) -> str:
        if self.editing:
            return tr("Enter save · Esc discard")
        if self.on_review:
            first = tr("↑↓ move · Space toggle") if self.review.commands else ""
            second = tr("Enter Apply · Esc back · Ctrl+C cancel")
        else:
            first = tr("↑↓ move · Space edit") if self.option().fields else tr("↑↓ move · Space toggle")
            second = tr("Enter Next · Esc back · Ctrl+C cancel") if self.current else tr("Enter Next · Ctrl+C cancel")
        return f"{self.notice or first}\n{second}"

    def editor_label(self) -> str:
        if self.editing:
            option, index, _ = self.editing
            return option.fields[index].label + "  "
        return tr("Reason") + "  "

    def editor_visible(self) -> bool:
        return self.editing is not None or self.reason_focused()

    def reason_focused(self) -> bool:
        rows = self.rows()
        return self.on_review and bool(rows) and rows[self.cursors[self.current]] == REASON

    def move(self, step: int) -> None:
        self.notice = ""
        size = len(self.rows()) if self.on_review else len(self.pages[self.current][1])
        if size:
            self.cursors[self.current] = (self.cursors[self.current] + step) % size

    def toggle(self) -> str | None:
        self.notice = ""
        if self.on_review:
            if self.rows() and self.rows()[self.cursors[self.current]] == COMMANDS:
                self.answers.run_commands = not self.answers.run_commands
            return None
        option = self.option()
        if option.fields and not option.locked and option.available(self.answers.selected):
            draft = [self.answers.values.get(item.key, "") for item in option.fields]
            self.editing = (option, 0, draft)
            return draft[0]
        toggle_option(self.pages[self.current][1], self.cursors[self.current], self.answers.selected)
        return None

    def save_field(self, text: str) -> str | None:
        assert self.editing is not None
        option, index, draft = self.editing
        draft[index] = text.strip() or draft[index]
        if index + 1 < len(option.fields):
            self.editing = (option, index + 1, draft)
            return draft[index + 1]
        self.answers.values.update(zip((item.key for item in option.fields), draft))
        self.editing = None
        return None

    def advance(self) -> bool:
        self.notice = ""
        if not self.on_review:
            self.current += 1
            if self.on_review:
                self.review = self.describe(self.answers)
                self.cursors[self.current] = 0
            return False
        if self.review.relaxed and not self.answers.reason.strip():
            self.notice = tr("Enter a reason or press Esc to go back.")
            return False
        return True

    def back(self) -> None:
        if self.editing:
            self.editing = None
            return
        if self.current == 0:
            self.notice = tr("Already on the first page · Ctrl+C cancel")
            return
        self.notice = ""
        self.current -= 1


def _sync_editor(wizard: Wizard, editor: Any, listing: Any, editor_window: Any, event: Any, text: str | None = None) -> None:
    if text is not None:
        editor.text = text
        editor.cursor_position = len(text)
    elif wizard.reason_focused():
        editor.text = wizard.answers.reason
        editor.cursor_position = len(wizard.answers.reason)
    event.app.layout.focus(editor_window if wizard.editor_visible() else listing)


def _bind_keys(wizard: Wizard, editor: Any, listing: Any, editor_window: Any,
               typing: Any, editing: Any) -> Any:
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

    keys = KeyBindings()

    def keep_reason() -> None:
        if wizard.reason_focused():
            wizard.answers.reason = editor.text

    @keys.add("up", filter=~editing)
    @keys.add("down", filter=~editing)
    def move(event: KeyPressEvent) -> None:
        keep_reason()
        wizard.move(-1 if event.key_sequence[-1].key == "up" else 1)
        _sync_editor(wizard, editor, listing, editor_window, event)

    @keys.add(" ", filter=~typing)
    def toggle(event: KeyPressEvent) -> None:
        _sync_editor(wizard, editor, listing, editor_window, event, wizard.toggle())

    @keys.add("enter")
    def advance(event: KeyPressEvent) -> None:
        if wizard.editing:
            _sync_editor(wizard, editor, listing, editor_window, event, wizard.save_field(editor.text))
            return
        keep_reason()
        if wizard.advance():
            event.app.exit(result=None)
            return
        _sync_editor(wizard, editor, listing, editor_window, event)

    @keys.add("escape", eager=True)
    def back(event: KeyPressEvent) -> None:
        keep_reason()
        wizard.back()
        _sync_editor(wizard, editor, listing, editor_window, event)

    @keys.add("c-c")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit(exception=KeyboardInterrupt())

    return keys


def choose(pages: list[Page], answers: Answers, describe: Callable[[Answers], Review]) -> None:
    from prompt_toolkit.application import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.formatted_text import FormattedText
    from prompt_toolkit.layout import (
        BufferControl,
        ConditionalContainer,
        FormattedTextControl,
        HSplit,
        Layout,
        VSplit,
        Window,
    )

    wizard = Wizard(pages, answers, describe)
    editor = Buffer(multiline=False)
    listing = FormattedTextControl(lambda: FormattedText(wizard.listing()), focusable=True,
                                   get_cursor_position=lambda: Point(0, wizard.cursor_line()))
    editor_window = Window(BufferControl(editor), height=1)
    typing = Condition(lambda: wizard.editor_visible())
    keys = _bind_keys(wizard, editor, listing, editor_window, typing, Condition(lambda: wizard.editing is not None))
    layout = Layout(HSplit([
        Window(FormattedTextControl(wizard.title, style="bold"), height=1),
        Window(listing, wrap_lines=True, always_hide_cursor=True),
        ConditionalContainer(VSplit([
            Window(FormattedTextControl(wizard.editor_label, style="bold"), dont_extend_width=True),
            editor_window,
        ], height=1), filter=typing),
        Window(FormattedTextControl(wizard.help_text, style="bold"), height=2, wrap_lines=True),
    ]), focused_element=listing)
    app: Application[None] = Application(layout=layout, key_bindings=keys, full_screen=True)
    app.ttimeoutlen = 0.15
    app.run()
