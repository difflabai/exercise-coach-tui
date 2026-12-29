"""The workout as shareable text, and getting it onto the clipboard."""

import base64
import os
import re
import subprocess

from .models import Cassette, Phase
from .state import format_exercise_log

# How long a clipboard tool gets to finish. Healthy ones return in a few
# milliseconds; one that is still running after this is serving the text.
TOOL_WAIT = 0.5

# Clipboard tools still serving their text from the foreground.
_holding: list[subprocess.Popen] = []


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def shared_phases(cassette: Cassette) -> list[Phase]:
    """The main work, or every phase of a workout that has none."""
    main = [p for p in cassette.phases if p.type == "main" and any(g.exercises for g in p.groups)]
    return main or cassette.phases


def render_share_text(cassette: Cassette, note: str = "") -> str:
    """The log lines worth posting: the main work, without warmup, cooldown
    or context exercises. A workout with no main phase shares every phase.
    `note` follows the lines after a blank one."""
    lines = [
        format_exercise_log(ex, group)
        for phase in shared_phases(cassette)
        for group in phase.groups
        for ex in group.exercises
    ]
    return "\n\n".join(part for part in ("\n".join(lines), note.strip()) if part)


def as_code_block(text: str) -> str:
    """`text` as a Markdown code block, fenced so it cannot close itself."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


# ---------------------------------------------------------------------------
# Clipboard
# ---------------------------------------------------------------------------

def _clipboard_tools() -> list[list[str]]:
    """The commands worth trying here, best first.

    Over ssh, wl-copy and pbcopy would fill the clipboard of the far machine
    and report success, so only a forwarded X display or the terminal itself
    can reach the one the user pastes from."""
    remote = bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))
    tools = []
    if os.environ.get("WAYLAND_DISPLAY") and not remote:
        # Naming the type skips wl-copy's slow guess through xdg-mime.
        tools.append(["wl-copy", "--type", "text/plain"])
    if os.environ.get("DISPLAY"):
        tools.append(["xclip", "-selection", "clipboard"])
        tools.append(["xsel", "--clipboard", "--input"])
    if not remote:
        tools.append(["pbcopy"])
    if os.environ.get("TMUX"):
        # tmux sends the OSC 52 itself, which its default settings allow;
        # they drop the same sequence when a program inside it sends one.
        tools.append(["tmux", "load-buffer", "-w", "-"])
    return tools


def _run_tool(command: list[str], data: bytes) -> bool:
    """Hand `data` to a clipboard tool. Never waits longer than TOOL_WAIT."""
    try:
        # Output goes to /dev/null, not a pipe: the copy these tools leave in
        # the background would hold a pipe open and the wait would never end.
        proc = subprocess.Popen(
            command, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,  # Ctrl-C here must not empty the clipboard
        )
    except OSError:
        return False
    try:
        proc.communicate(data, timeout=TOOL_WAIT)
    except subprocess.TimeoutExpired:
        if proc.stdin.closed:  # took all the text and stays to serve it
            _holding[:] = [p for p in _holding if p.poll() is None] + [proc]
            return True
        proc.kill()
        proc.wait()
        proc.stdin.close()
        return False
    return proc.returncode == 0


def osc52(data: bytes, *, tmux: bool) -> bytes:
    """The escape sequence that asks the terminal to set its clipboard."""
    sequence = b"\x1b]52;c;" + base64.b64encode(data) + b"\x07"
    if tmux:  # passthrough: every ESC inside is doubled
        return b"\x1bPtmux;" + sequence.replace(b"\x1b", b"\x1b\x1b") + b"\x1b\\"
    return sequence


def _write_tty(data: bytes) -> bool:
    """Write past sys.stdout, which Rich's Live replaces while a screen is up."""
    try:
        with open("/dev/tty", "wb") as tty:
            tty.write(data)
    except OSError:
        return False
    return True


def copy_to_clipboard(text: str) -> str | None:
    """Copy `text`. Returns the backend that took it, or None.

    A terminal never says whether it obeyed. So "osc52" means it was asked,
    and "tmux" means the text is in tmux's paste buffer and the terminal was
    asked too. Every other name is a tool that has the text."""
    data = text.encode("utf-8", "replace")
    for command in _clipboard_tools():
        if _run_tool(command, data):
            return command[0]
    if os.environ.get("TERM", "") in ("", "dumb", "linux"):
        return None
    return "osc52" if _write_tty(osc52(data, tmux=bool(os.environ.get("TMUX")))) else None
