#!/usr/bin/env python3
"""Send real mouse and keyboard input on macOS, with the same Input class as real_input.py (which verify-firefox.py
imports on Linux).

Runs real_input_mac.swift (Quartz events) as one process which reads its commands from stdin, so that a key held down
stays held between calls. Compiles it first, into the same temporary file as verify-chrome.js.
Requirements: macOS with the Xcode Command Line Tools (swiftc), and the Accessibility permission for the app which runs
it (eg: Visual Studio Code or Terminal: System Settings > Privacy & Security > Accessibility).
"""
import hashlib
import os
import subprocess
import tempfile

SWIFT_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'real_input_mac.swift')

# The commands of real_input_mac.swift, under the names of the Linux codes in real_input.py
BTN_LEFT, BTN_RIGHT = 'left', 'right'
KEYSYM_TAB, KEYSYM_RETURN, KEYSYM_ESCAPE = 'tab', 'return', 'esc'
KEYSYM_UP, KEYSYM_DOWN = 'up', 'down'
KEYSYM_SHIFT_L, KEYSYM_CONTROL_L, KEYSYM_ALT_L = 'shift', 'ctrl', 'alt'
MODIFIER_KEYS = (KEYSYM_SHIFT_L, KEYSYM_CONTROL_L, KEYSYM_ALT_L)


def compile_program():
    """Compile the Swift program once for each version of its source, and return its path."""
    with open(SWIFT_SOURCE, 'rb') as source:
        digest = hashlib.sha256(source.read()).hexdigest()[:12]
    program = os.path.join(tempfile.gettempdir(), f'double-right-click-real-input-{digest}')
    if not os.path.exists(program):
        # Renamed once complete, so that an interrupted build leaves no broken program behind
        subprocess.run(['swiftc', '-O', '-o', f'{program}.partial', SWIFT_SOURCE], check=True)
        os.replace(f'{program}.partial', program)
    return program


class Input:
    def __init__(self):
        program = compile_program()
        # Without any command, it only checks the Accessibility permission (macOS drops the events of an app without it)
        permission = subprocess.run([program], capture_output=True, text=True)
        if permission.returncode:
            raise RuntimeError(permission.stderr.strip())
        self.process = subprocess.Popen([program, '--stdin'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True)

    def _run(self, *commands):
        self.process.stdin.write(' '.join(str(command) for command in commands) + '\n')
        self.process.stdin.flush()
        if self.process.stdout.readline().strip() != 'ok':
            raise RuntimeError(f'real_input_mac.swift failed on: {" ".join(str(command) for command in commands)}')

    def move_to(self, x, y):
        self._run('move', x, y)

    def move_by(self, dx, dy):
        self._run('rel', dx, dy)

    def click(self, button, hold_seconds=0.03):
        if button == BTN_RIGHT:
            self._run('right-hold', hold_seconds)
        else:
            self._run(button)

    def key(self, key, pressed=None):
        if key in MODIFIER_KEYS:
            states = (True, False) if pressed is None else (pressed,)
            for state in states:
                self._run(f'{key}-{"down" if state else "up"}')
        elif key == KEYSYM_ESCAPE:
            self._run('esc')
        else:
            self._run('key', key)

    def type_text(self, text):
        for char in text:
            if char == '\t':
                self.key(KEYSYM_TAB)
            elif char == ' ':
                self._run('key', 'space')
            else:
                self._run('type', char)

    def stop(self):
        # Closing stdin ends the program, which releases the keys still held
        try:
            self.process.stdin.close()
            self.process.wait(timeout=5)
        except Exception:
            self.process.kill()
