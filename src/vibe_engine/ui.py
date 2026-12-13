from __future__ import annotations


def confirm(message: str, *, default: bool = False) -> bool:
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.shortcuts import PromptSession

    bindings = KeyBindings()
    suffix = " [Y/n] " if default else " [y/N] "

    @bindings.add("y")
    @bindings.add("Y")
    def yes(event: KeyPressEvent) -> None:
        event.app.exit(result=True)

    @bindings.add("n")
    @bindings.add("N")
    def no(event: KeyPressEvent) -> None:
        event.app.exit(result=False)

    @bindings.add("enter")
    def choose_default(event: KeyPressEvent) -> None:
        event.app.exit(result=default)

    @bindings.add("escape", eager=True)
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit(result=False)

    @bindings.add("c-c")
    def interrupt(event: KeyPressEvent) -> None:
        event.app.exit(exception=KeyboardInterrupt())

    @bindings.add(Keys.Any)
    def ignore(event: KeyPressEvent) -> None:
        pass

    return PromptSession(message + suffix, key_bindings=bindings).prompt()
