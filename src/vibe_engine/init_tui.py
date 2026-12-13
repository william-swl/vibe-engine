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


def _section(title: str, items: list[str], lines: list[tuple[str, str]]) -> None:
    if items:
        lines.append(("bold", title + "\n"))
        lines.extend(("", f"  {item}\n") for item in items)


def review_lines(review: Review) -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = []
    _section(tr("Changes"), review.changes, lines)
    _section(tr("Installation"), review.installation, lines)
    _section(tr("Checks to be relaxed"), review.relaxed, lines)
    if not (review.changes or review.installation or review.relaxed or review.commands):
        lines.append(("", tr("No changes needed.") + "\n"))
    return lines


def command_lines(review: Review, focused: bool, run_commands: bool) -> list[tuple[str, str]]:
    if not review.commands:
        return []
    marker = "[x]" if run_commands else "[ ]"
    lines: list[tuple[str, str]] = [
        ("bold", tr("Commands") + "\n"),
        ("reverse" if focused else "", f"{'›' if focused else ' '} {marker} {tr('Run project commands in this trusted project')}\n"),
    ]
    lines.extend(("", f"      {run}\n") for run in review.commands)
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
        self.review_scroll = 0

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
            return review_lines(self.review)
        return option_lines(self.pages[self.current][1], self.cursors[self.current], self.answers)

    def command_listing(self) -> list[tuple[str, str]]:
        return command_lines(self.review, self.commands_focused(), self.answers.run_commands)

    def cursor_line(self) -> int:
        if self.on_review:
            return self.review_scroll
        return self.cursors[self.current]

    def commands_focused(self) -> bool:
        return self.on_review and bool(self.rows()) and self.rows()[self.cursors[self.current]] == COMMANDS

    def reason_focused(self) -> bool:
        return self.on_review and bool(self.rows()) and self.rows()[self.cursors[self.current]] == REASON

    def space_action(self) -> str:
        if self.on_review:
            return "toggle" if self.commands_focused() else ""
        option = self.option()
        if option.locked or not option.available(self.answers.selected):
            return ""
        return "edit" if option.fields else "toggle"

    def help_text(self) -> str:
        if self.editing:
            _, index, _ = self.editing
            return tr("Enter save · Esc back") if index else tr("Enter save · Esc cancel")
        parts = [tr("↑↓ move")] if not self.on_review or len(self.rows()) > 1 else []
        action = self.space_action()
        if action == "edit":
            parts.append(tr("Space edit"))
        elif action == "toggle":
            parts.append(tr("Space toggle"))
        if self.on_review:
            parts.append(tr("PgUp/PgDn scroll") if self.reason_focused() else tr("PgUp/PgDn · Home/End scroll"))
        first = " · ".join(parts)
        if self.on_review:
            second = tr("Enter Apply · Esc back · Ctrl+C cancel")
        else:
            second = tr("Enter Next · Esc back · Ctrl+C cancel") if self.current else tr("Enter Next · Ctrl+C cancel")
        return f"{self.notice or first}\n{second}"

    def editor_label(self) -> str:
        if self.editing:
            option, index, _ = self.editing
            return "  " + option.fields[index].label + "  "
        return "  " + tr("Reason") + "  "

    def editor_visible(self) -> bool:
        return self.editing is not None or (self.on_review and bool(self.review.relaxed))

    def editor_focused(self) -> bool:
        return self.editing is not None or self.reason_focused()

    def scroll(self, step: int) -> None:
        last = max(0, len(review_lines(self.review)) - 1)
        self.review_scroll = min(max(0, self.review_scroll + step), last)

    def scroll_to(self, *, end: bool) -> None:
        self.review_scroll = max(0, len(review_lines(self.review)) - 1) if end else 0

    def move(self, step: int) -> None:
        self.notice = ""
        size = len(self.rows()) if self.on_review else len(self.pages[self.current][1])
        if size:
            self.cursors[self.current] = (self.cursors[self.current] + step) % size

    def toggle(self) -> str | None:
        self.notice = ""
        if self.on_review:
            if self.commands_focused():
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
                self.review_scroll = 0
            return False
        if self.review.relaxed and not self.answers.reason.strip():
            self.notice = tr("Enter a reason or press Esc to go back.")
            self.cursors[self.current] = 0
            return False
        return True

    def back(self, text: str = "") -> str | None:
        if self.editing:
            option, index, draft = self.editing
            draft[index] = text.strip() or draft[index]
            if index:
                self.editing = (option, index - 1, draft)
                return draft[index - 1]
            self.editing = None
            return None
        if self.current == 0:
            self.notice = tr("Already on the first page · Ctrl+C cancel")
            return None
        self.notice = ""
        self.current -= 1
        return None


def _focus_target(wizard: Wizard, top: Any, bottom: Any, editor_window: Any) -> Any:
    if wizard.editor_focused():
        return editor_window
    if wizard.commands_focused():
        return bottom
    return top


def _sync_editor(wizard: Wizard, editor: Any, top: Any, bottom: Any, editor_window: Any, event: Any,
                 text: str | None = None) -> None:
    if text is not None:
        editor.text = text
        editor.cursor_position = len(text)
    elif wizard.reason_focused():
        editor.text = wizard.answers.reason
        editor.cursor_position = len(wizard.answers.reason)
    event.app.layout.focus(_focus_target(wizard, top, bottom, editor_window))


def _page_height(event: Any, top: Any) -> int:
    info = getattr(top, "render_info", None)
    return max(1, info.window_height) if info is not None else 10


def _step(event: Any, negative: str) -> int:
    return -1 if event.key_sequence[-1].key == negative else 1


@dataclass
class _KeyContext:
    wizard: Wizard
    editor: Any
    top: Any
    bottom: Any
    editor_window: Any
    typing: Any
    editing: Any
    reviewing: Any

    def keep_reason(self) -> None:
        if self.wizard.reason_focused():
            self.wizard.answers.reason = self.editor.text

    def sync(self, event: Any, text: str | None = None) -> None:
        _sync_editor(self.wizard, self.editor, self.top, self.bottom, self.editor_window, event, text)


def _bind_move(keys: Any, ctx: _KeyContext) -> None:
    from prompt_toolkit.key_binding import KeyPressEvent

    @keys.add("up", filter=~ctx.editing)
    @keys.add("down", filter=~ctx.editing)
    def move(event: KeyPressEvent) -> None:
        ctx.keep_reason()
        ctx.wizard.move(_step(event, "up"))
        ctx.sync(event)


def _bind_toggle(keys: Any, ctx: _KeyContext) -> None:
    from prompt_toolkit.key_binding import KeyPressEvent

    @keys.add(" ", filter=~ctx.typing)
    def toggle(event: KeyPressEvent) -> None:
        ctx.sync(event, ctx.wizard.toggle())


def _bind_advance(keys: Any, ctx: _KeyContext) -> None:
    from prompt_toolkit.key_binding import KeyPressEvent

    @keys.add("enter")
    def advance(event: KeyPressEvent) -> None:
        if ctx.wizard.editing:
            ctx.sync(event, ctx.wizard.save_field(ctx.editor.text))
            return
        ctx.keep_reason()
        if ctx.wizard.advance():
            event.app.exit(result=None)
            return
        ctx.sync(event)


def _bind_back(keys: Any, ctx: _KeyContext) -> None:
    from prompt_toolkit.key_binding import KeyPressEvent

    @keys.add("escape", eager=True)
    def back(event: KeyPressEvent) -> None:
        ctx.keep_reason()
        ctx.sync(event, ctx.wizard.back(ctx.editor.text))


def _bind_scroll(keys: Any, ctx: _KeyContext) -> None:
    from prompt_toolkit.key_binding import KeyPressEvent

    def page(event: KeyPressEvent, *, end: int) -> None:
        ctx.keep_reason()
        ctx.wizard.scroll(end * _page_height(event, ctx.top))
        ctx.sync(event)

    @keys.add("pageup", filter=ctx.reviewing & ~ctx.editing)
    @keys.add("pagedown", filter=ctx.reviewing & ~ctx.editing)
    def pages(event: KeyPressEvent) -> None:
        page(event, end=_step(event, "pageup"))

    @keys.add("home", filter=ctx.reviewing & ~ctx.typing)
    @keys.add("end", filter=ctx.reviewing & ~ctx.typing)
    def jump(event: KeyPressEvent) -> None:
        ctx.keep_reason()
        ctx.wizard.scroll_to(end=event.key_sequence[-1].key == "end")
        ctx.sync(event)


def _bind_cancel(keys: Any) -> None:
    from prompt_toolkit.key_binding import KeyPressEvent

    @keys.add("c-c")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit(exception=KeyboardInterrupt())


def _bind_keys(wizard: Wizard, editor: Any, top: Any, bottom: Any, editor_window: Any,
               typing: Any, editing: Any, reviewing: Any) -> Any:
    from prompt_toolkit.key_binding import KeyBindings

    keys = KeyBindings()
    ctx = _KeyContext(wizard, editor, top, bottom, editor_window, typing, editing, reviewing)
    _bind_move(keys, ctx)
    _bind_toggle(keys, ctx)
    _bind_advance(keys, ctx)
    _bind_back(keys, ctx)
    _bind_scroll(keys, ctx)
    _bind_cancel(keys)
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
    top_control = FormattedTextControl(lambda: FormattedText(wizard.listing()), focusable=True,
                                       get_cursor_position=lambda: Point(0, wizard.cursor_line()))
    bottom_control = FormattedTextControl(lambda: FormattedText(wizard.command_listing()), focusable=True,
                                          get_cursor_position=lambda: Point(0, 0))
    top_window = Window(top_control, wrap_lines=True, always_hide_cursor=True)
    bottom_window = Window(bottom_control, wrap_lines=True, always_hide_cursor=True)
    editor_window = Window(BufferControl(editor), height=1)
    typing = Condition(lambda: wizard.editor_focused())
    editing = Condition(lambda: wizard.editing is not None)
    reviewing = Condition(lambda: wizard.on_review)
    keys = _bind_keys(wizard, editor, top_window, bottom_window, editor_window, typing, editing, reviewing)
    layout = Layout(HSplit([
        Window(FormattedTextControl(wizard.title, style="bold"), height=1),
        top_window,
        ConditionalContainer(VSplit([
            Window(FormattedTextControl(wizard.editor_label, style="bold"), dont_extend_width=True),
            editor_window,
        ], height=1), filter=Condition(lambda: wizard.editor_visible())),
        ConditionalContainer(bottom_window, filter=Condition(lambda: wizard.on_review and bool(wizard.review.commands))),
        Window(FormattedTextControl(wizard.help_text, style="bold"), height=2, wrap_lines=True),
    ]), focused_element=_focus_target(wizard, top_window, bottom_window, editor_window))
    app: Application[None] = Application(layout=layout, key_bindings=keys, full_screen=True)
    app.ttimeoutlen = 0.15
    app.run()
