#!/usr/bin/env python3
"""Check the extension in a real Firefox window with real mouse and keyboard input.

Playwright cannot load extensions into Firefox, and synthetic page events never open Firefox's native context menu, which
is what breaks double right click on Linux and macOS. This script instead:

- launches Firefox through geckodriver and installs the extension as a temporary add-on
- serves the test pages from a local web server; only the check on one of Firefox's restricted domains needs internet
  access, and it is skipped without it
- sends OS-level clicks and key presses through scripts/real-input/real_input.py (GNOME's RemoteDesktop D-Bus API), or
  on macOS through scripts/real-input/real_input_mac.py (Quartz events)
- reads the outcome (open tabs, page events, the state of the options page) back through WebDriver

Requirements: geckodriver on PATH (the Firefox snap ships one; on macOS: brew install geckodriver), and Linux with GNOME
(Wayland or X11) and python3-gi, or macOS with the Xcode Command Line Tools and the Accessibility permission for the app
which runs this (eg: Visual Studio Code or Terminal).
It takes over the mouse and keyboard for about four minutes: do not touch them while it runs.

Usage: npm run verify:firefox (generates dist/firefox first), or
python3 scripts/verify-firefox/verify-firefox.py [path/to/extension]

With --sites (npm run verify:firefox:sites), it checks the gesture on the real sites of tests/shared/real-sites.json
instead. That needs internet access and takes about 5 minutes.
"""
import argparse
import base64
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
IS_MAC = sys.platform == 'darwin'

# Real input through GNOME's RemoteDesktop D-Bus API, or on macOS through Quartz events, shared with verify-chrome.js
sys.path.insert(0, os.path.join(REPO_ROOT, 'scripts', 'real-input'))
if IS_MAC:
    from real_input_mac import (  # noqa: E402
        BTN_LEFT, BTN_RIGHT, KEYSYM_ALT_L, KEYSYM_CONTROL_L, KEYSYM_DOWN, KEYSYM_ESCAPE, KEYSYM_RETURN, KEYSYM_SHIFT_L,
        KEYSYM_UP, Input
    )
else:
    from real_input import (  # noqa: E402
        BTN_LEFT, BTN_RIGHT, KEYSYM_ALT_L, KEYSYM_CONTROL_L, KEYSYM_DOWN, KEYSYM_ESCAPE, KEYSYM_RETURN, KEYSYM_SHIFT_L,
        KEYSYM_UP, Input
    )

ARGUMENT_PARSER = argparse.ArgumentParser(description='Check the extension in a real Firefox window with real input.')
ARGUMENT_PARSER.add_argument('extension_dir', nargs='?', default=os.path.join(REPO_ROOT, 'dist', 'firefox'),
                             help='the extension folder to load (default: dist/firefox)')
ARGUMENT_PARSER.add_argument('--sites', action='store_true',
                             help='check the gesture on the real sites of tests/shared/real-sites.json instead')
ARGUMENTS = ARGUMENT_PARSER.parse_args()

EXTENSION_DIR = os.path.abspath(ARGUMENTS.extension_dir)

with open(os.path.join(EXTENSION_DIR, 'manifest.json')) as manifest_file:
    ADDON_ID = json.load(manifest_file)['browser_specific_settings']['gecko']['id']
# Fixed internal UUID, so the options page URL is known up front
ADDON_UUID = '0d7c4a5e-3b1f-4c62-9a8e-5f2b7c1d9e40'
OPTIONS_URL = f'moz-extension://{ADDON_UUID}/options.html'
OPTIONS_TITLE = 'Double Right Click - close tab & more'
# The dropdowns of the options page, by their ids (there is no Cmd row outside macOS), and their options
GESTURE_DROPDOWNS = {'plain': 'double-right-click-action', 'shift': 'shift-double-right-click-action',
                     'ctrl': 'ctrl-double-right-click-action', 'alt': 'alt-double-right-click-action',
                     **({'meta': 'meta-double-right-click-action'} if IS_MAC else {})}
SAME_AS_DOUBLE_RIGHT_CLICK = 'Same as Double right click'
ACTION_LABELS = ['Do nothing', 'Close tab', 'Go back', 'Reload', 'Hard reload', 'New tab',
                 'Duplicate tab', 'Reopen last closed tab']
DEFAULT_GESTURES = {gesture: 'Close tab' if gesture == 'plain' else SAME_AS_DOUBLE_RIGHT_CLICK
                    for gesture in GESTURE_DROPDOWNS}
# The Tab presses from the top of the options page to its controls: the gesture dropdowns, the radio buttons, the
# dropdown of the maximum time, then "Done"
TABS_TO_MAXIMUM_TIME_DROPDOWN = len(GESTURE_DROPDOWNS) + 2
TABS_TO_DONE = len(GESTURE_DROPDOWNS) + 3
# A plain text page on one of the domains where Firefox runs no extension scripts
RESTRICTED_DOMAIN_URL = 'https://support.mozilla.org/robots.txt'
TEST_PAGE = ('<!doctype html><html><head><title>Test page</title></head>'
             '<body style="height:100vh">Test page</body></html>')
# A page which shows its own context menu cancels the browser's one, so nothing swallows parts of a right click there
CANCEL_CONTEXT_MENU_PATH = '/cancel-context-menu'
CANCEL_CONTEXT_MENU_PAGE = TEST_PAGE.replace(
    '</body>', '<script>document.addEventListener("contextmenu", (e) => e.preventDefault());</script></body>')
# Pages which keep the main thread busy for 200 ms on a right press, as a heavy site can (in "mousedown", or in
# "contextmenu"), and one which starts a task of 300 ms right after it. Firefox opens its context menu only once the
# page is done with "contextmenu", so the "mouseup" of a short right click reaches a busy page.
BUSY_RIGHT_PRESS_SCRIPT = ('<script>document.addEventListener("TYPE", (e) => { if (e.button === 2) {'
                           ' const end = performance.now() + 200; while (performance.now() < end) {} } });</script>')
BUSY_MOUSEDOWN_PATH = '/busy-mousedown'
BUSY_MOUSEDOWN_PAGE = TEST_PAGE.replace('</body>', BUSY_RIGHT_PRESS_SCRIPT.replace('TYPE', 'mousedown') + '</body>')
BUSY_CONTEXT_MENU_PATH = '/busy-context-menu'
BUSY_CONTEXT_MENU_PAGE = TEST_PAGE.replace('</body>',
                                          BUSY_RIGHT_PRESS_SCRIPT.replace('TYPE', 'contextmenu') + '</body>')
LONG_TASK_AFTER_RIGHT_PRESS_PATH = '/long-task-after-right-press'
LONG_TASK_AFTER_RIGHT_PRESS_PAGE = TEST_PAGE.replace(
    '</body>',
    '<script>document.addEventListener("mousedown", (e) => { if (e.button === 2) { setTimeout(() => {'
    ' const end = performance.now() + 300; while (performance.now() < end) {} }); } });</script></body>')
# A page which uses the "on<event>" properties of the document, which Firefox shares with content scripts
OWN_HANDLERS_PATH = '/own-handlers'
OWN_HANDLERS_PAGE = TEST_PAGE.replace(
    '</body>',
    '<script>window.__ownHandlerCalls = [];'
    'document.onmousedown = () => window.__ownHandlerCalls.push("mousedown");'
    'document.onmouseup = () => window.__ownHandlerCalls.push("mouseup");</script></body>')
# Requests below this path get no answer while the checks run, so a page which uses one of them does not finish loading
STALLED_PATH = '/stalled/'
# A page which stalls inside its <head>, so its document never gets a body
STALLED_HEAD_PATH = '/stalled-head'
STALLED_HEAD_PAGE = TEST_PAGE.replace('</head>', f'<script src="{STALLED_PATH}script.js"></script></head>')
# A page which shows its content while an image keeps it loading
STALLED_IMAGE_PATH = '/stalled-image'
STALLED_IMAGE_PAGE = TEST_PAGE.replace('</body>', f'<img src="{STALLED_PATH}image.png"></body>')
# A page covered by a frame whose own page does not arrive. Such a frame shows an empty placeholder document.
LATE_FRAME_PATH = '/late-frame'
LATE_FRAME_PAGE = TEST_PAGE.replace(
    '</body>',
    f'<iframe src="{STALLED_PATH}frame" style="position:fixed;left:0;top:0;width:100%;height:100%;border:0"></iframe>'
    '</body>')
STALLED_REQUESTS_RELEASED = threading.Event()
# A page whose requests get recorded with their Cache-Control header: a reload which skips the cache asks for "no-cache"
HARD_RELOAD_PATH = '/hard-reload'
HARD_RELOAD_REQUESTS = []
HARD_RELOAD_REQUESTS_LOCK = threading.Lock()
# Bound without listening: the port refuses connections, so a tab which opens it shows one of the browser's error pages
REFUSING_SOCKET = socket.socket()
REFUSING_SOCKET.bind(('127.0.0.1', 0))
ERROR_PAGE_URL = f'http://127.0.0.1:{REFUSING_SOCKET.getsockname()[1]}/'

with socket.socket() as free_port_probe:
    free_port_probe.bind(('127.0.0.1', 0))
    GECKODRIVER_PORT = free_port_probe.getsockname()[1]
BASE_URL = f'http://127.0.0.1:{GECKODRIVER_PORT}'

# The real sites to check with --sites; the Playwright tests and verify-chrome.js read the same list
with open(os.path.join(REPO_ROOT, 'tests', 'shared', 'real-sites.json')) as sites_file:
    REAL_SITES = [site for site in json.load(sites_file) if 'firefox' in site.get('browsers', ['firefox'])]

# A spot inside the page of the full screen window
POINTER = (600, 450)

# Returns the middle of the first element which matches the selector (given as the argument), as far as it is inside
# the viewport, or null when no such element is showing. Also looks inside the shadow trees of the page.
FIND_MIDDLE_OF_ELEMENT = """
const find = (root) => {
    const found = root.querySelector(arguments[0]);
    if (found) {
        return found;
    }
    for (const element of root.querySelectorAll('*')) {
        const foundInShadowTree = element.shadowRoot && find(element.shadowRoot);
        if (foundInShadowTree) {
            return foundInShadowTree;
        }
    }
    return null;
};
const element = find(document);
if (!element) {
    return null;
}
element.scrollIntoView({ block: 'center' });
const box = element.getBoundingClientRect();
if (!box.width || !box.height) {
    return null;
}
return [
    Math.round(Math.min(box.x + box.width / 2, window.innerWidth - 1)),
    Math.round(Math.min(box.y + box.height / 2, window.innerHeight - 1))
];
"""

# Records the mouse events a page receives, to explain a failure
EVENT_LOGGER = """
window.__events = [];
for (const type of ['mousedown', 'mouseup', 'contextmenu']) {
    document.addEventListener(type, (e) => window.__events.push(`${type}:${e.button}`), true);
}
"""


# ---- Test pages ----

class TestPageHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith(STALLED_PATH):
            # Released once the checks are over, when nothing waits for the answer any more
            STALLED_REQUESTS_RELEASED.wait()
            return
        if self.path == HARD_RELOAD_PATH:
            with HARD_RELOAD_REQUESTS_LOCK:
                HARD_RELOAD_REQUESTS.append(self.headers.get('Cache-Control'))
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        pages = {CANCEL_CONTEXT_MENU_PATH: CANCEL_CONTEXT_MENU_PAGE, OWN_HANDLERS_PATH: OWN_HANDLERS_PAGE,
                 STALLED_HEAD_PATH: STALLED_HEAD_PAGE, STALLED_IMAGE_PATH: STALLED_IMAGE_PAGE,
                 LATE_FRAME_PATH: LATE_FRAME_PAGE, BUSY_MOUSEDOWN_PATH: BUSY_MOUSEDOWN_PAGE,
                 BUSY_CONTEXT_MENU_PATH: BUSY_CONTEXT_MENU_PAGE,
                 LONG_TASK_AFTER_RIGHT_PRESS_PATH: LONG_TASK_AFTER_RIGHT_PRESS_PAGE}
        self.wfile.write(pages.get(self.path, TEST_PAGE).encode())

    def log_message(self, *args):
        pass


# The content script only runs in http(s) pages, so the test pages are served from a local web server
TEST_SERVER = http.server.ThreadingHTTPServer(('127.0.0.1', 0), TestPageHandler)
TEST_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}/'
CANCEL_CONTEXT_MENU_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{CANCEL_CONTEXT_MENU_PATH}'
OWN_HANDLERS_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{OWN_HANDLERS_PATH}'
STALLED_HEAD_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{STALLED_HEAD_PATH}'
STALLED_IMAGE_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{STALLED_IMAGE_PATH}'
LATE_FRAME_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{LATE_FRAME_PATH}'
HARD_RELOAD_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{HARD_RELOAD_PATH}'
BUSY_MOUSEDOWN_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{BUSY_MOUSEDOWN_PATH}'
BUSY_CONTEXT_MENU_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{BUSY_CONTEXT_MENU_PATH}'
LONG_TASK_AFTER_RIGHT_PRESS_URL = f'http://127.0.0.1:{TEST_SERVER.server_port}{LONG_TASK_AFTER_RIGHT_PRESS_PATH}'


# ---- WebDriver (geckodriver) ----

def webdriver(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE_URL + path, data=data, method=method,
                                     headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b'{}').get('value')
    except urllib.error.HTTPError as err:
        value = json.loads(err.read() or b'{}').get('value', {})
        raise RuntimeError(f'{method} {path}: {value.get("error")}: {value.get("message")}') from None


def wait_for_geckodriver(driver, timeout_seconds=15):
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if driver.poll() is not None:
            raise RuntimeError(f'geckodriver exited with code {driver.returncode}')
        try:
            if webdriver('GET', '/status').get('ready'):
                return
        except (OSError, RuntimeError):
            pass  # not listening yet
        time.sleep(0.2)
    raise RuntimeError(f'geckodriver was not ready within {timeout_seconds} seconds')


class Browser:
    def __init__(self):
        caps = {'capabilities': {'alwaysMatch': {'browserName': 'firefox', 'moz:firefoxOptions': {
            'prefs': {'extensions.webextensions.uuids': json.dumps({ADDON_ID: ADDON_UUID}),
                      # Grants an optional permission without asking, still only on the user's action
                      'extensions.webextOptionalPermissionPrompts': False}}}}}
        response = webdriver('POST', '/session', caps)
        self.session = response['sessionId']

    def cmd(self, method, path, body=None):
        return webdriver(method, f'/session/{self.session}{path}', body)

    def install_extension(self):
        # Sent as an in-memory zip: the Firefox snap cannot read paths such as /tmp
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            for root, _, files in os.walk(EXTENSION_DIR):
                for name in files:
                    full_path = os.path.join(root, name)
                    archive.write(full_path, os.path.relpath(full_path, EXTENSION_DIR))
        self.cmd('POST', '/moz/addon/install',
                 {'addon': base64.b64encode(buffer.getvalue()).decode(), 'temporary': True})

    def handles(self):
        return self.cmd('GET', '/window/handles')

    def switch_to(self, handle):
        self.cmd('POST', '/window', {'handle': handle})

    def new_tab(self, url=None):
        handle = self.cmd('POST', '/window/new', {'type': 'tab'})['handle']
        self.switch_to(handle)
        if url:
            self.cmd('POST', '/url', {'url': url})
        return handle

    def run(self, script, args=()):
        return self.cmd('POST', '/execute/sync', {'script': script, 'args': list(args)})

    def quit(self):
        try:
            self.cmd('DELETE', '')
        except Exception:
            pass


# ---- Reading the options page through WebDriver ----

# Returns the state of the options page shown in the current tab, or null for another page. Marks each document with an
# id, which tells a reloaded page from the one before. Arguments: the title of the page, the ids of the gesture dropdowns
READ_OPTIONS_PAGE = """
if (document.title !== arguments[0] || document.readyState !== 'complete') {
    return null;
}
window.__documentId = window.__documentId || crypto.randomUUID();
const shown = (element) => !!element && element.checkVisibility();
const label = (select) => select && select.selectedOptions[0] ? select.selectedOptions[0].label : null;
const checked = document.querySelector('input[name="maximum-time-between-clicks-type"]:checked');
return [window.__documentId, {
    type: checked ? checked.value : null,
    value: label(document.querySelector('.maximum-time-between-clicks-value')),
    gestures: Object.fromEntries(Object.entries(arguments[1]).map(([gesture, id]) => [gesture,
        label(document.getElementById(id))])),
    access_missing: shown(document.querySelector('.sessions-permission-missing')),
    reset_shown: shown(document.querySelector('.reset-gestures'))
}];
"""


def read_options_page(browser):
    """Return (document id, shown state) for the options page in the current tab, or (None, None) if it is not there.

    The shown state looks like options_state('custom', '1000', shift='Reopen last closed tab').
    """
    try:
        found = browser.run(READ_OPTIONS_PAGE, [OPTIONS_TITLE, GESTURE_DROPDOWNS])
    except RuntimeError:
        found = None  # the document is being replaced
    return tuple(found) if found else (None, None)


def options_state(time_type, time_value, access_missing=False, **gestures):
    """Return the state of the options page with the given choices, and the defaults for the gestures not given."""
    shown_gestures = {gesture: gestures.get(gesture, default) for gesture, default in DEFAULT_GESTURES.items()}
    return {'type': time_type, 'value': time_value, 'gestures': shown_gestures, 'access_missing': access_missing,
            # "Reset" shows while a gesture differs from its default
            'reset_shown': shown_gestures != DEFAULT_GESTURES}


def wait_for_text_in_page(browser, text, timeout_seconds):
    """Poll until the page in the current tab shows `text`; return whether it did."""
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            # The whole document: the note of utils.alertNote is outside the <body>
            if browser.run('return document.documentElement.innerText.includes(arguments[0]);', [text]):
                return True
        except RuntimeError:
            return False  # the tab got closed
        time.sleep(0.2)
    return False


def wait_for_options_page(browser, expected, previous_document=None, timeout_seconds=10):
    """Poll until the options page shows `expected`; with `previous_document`, only a newer document counts."""
    document = state = None
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        document, state = read_options_page(browser)
        if document and document != previous_document and state == expected:
            break
        time.sleep(0.5)
    return document, state


# ---- Checks ----

results = []


def check(name, passed, detail=''):
    results.append((name, passed))
    print(f'{"PASS" if passed else "FAIL"}  {name}{f"  ({detail})" if detail else ""}', flush=True)


def open_test_page(browser, url=TEST_URL):
    handle = browser.new_tab(url)
    browser.run(EVENT_LOGGER)
    time.sleep(1)  # lets the content script read its setting
    return handle


def open_stalled_page(browser, url):
    handle = browser.new_tab()
    # Not through WebDriver's navigation command, which would wait for the page to finish loading
    browser.run(f'window.location.href = {json.dumps(url)};')
    time.sleep(1.5)
    return handle


def focus_page(mouse):
    mouse.move_to(*POINTER)
    mouse.click(BTN_LEFT)  # focuses the window; the extension ignores left clicks
    time.sleep(0.8)


def right_clicks(mouse, gap_seconds):
    mouse.click(BTN_RIGHT)
    time.sleep(gap_seconds)
    mouse.click(BTN_RIGHT)


def close_tab_if_open(browser, mouse, handle, keep):
    if handle in browser.handles():
        mouse.key(KEYSYM_ESCAPE)
        browser.switch_to(handle)
        browser.cmd('DELETE', '/window')
    browser.switch_to(keep)


def check_clicks(browser, mouse, keep):
    target = open_test_page(browser)
    focus_page(mouse)
    if not browser.run('return window.__events;'):
        raise RuntimeError('The test click did not reach the page: the pointer is not over the Firefox content area')

    browser.run('window.__events = [];')
    mouse.click(BTN_RIGHT)
    time.sleep(1.2)
    check('single right click keeps the tab open', target in browser.handles(),
          'events: ' + ', '.join(browser.run('return window.__events;') or []))
    mouse.key(KEYSYM_ESCAPE)
    time.sleep(1)

    browser.run('window.__events = [];')
    right_clicks(mouse, 0.15)
    time.sleep(1.5)
    closed = target not in browser.handles()
    check('double right click (mouse not moved) closes the tab', closed,
          '' if closed else 'events: ' + ', '.join(browser.run('return window.__events;') or []))
    close_tab_if_open(browser, mouse, target, keep)

    target = open_test_page(browser)
    right_clicks(mouse, 0.8)
    time.sleep(1.5)
    check('right clicks 800 ms apart keep the tab open (default 500 ms)', target in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)


def check_held_clicks(browser, mouse, keep):
    # Both the "mousedown" and the "mouseup" of a right click reach a page which cancels the context menu, and a real
    # click keeps the button down for a while
    target = open_test_page(browser, CANCEL_CONTEXT_MENU_URL)
    focus_page(mouse)

    browser.run('window.__events = [];')
    mouse.click(BTN_RIGHT, 0.12)
    time.sleep(1.2)
    still_open = target in browser.handles()
    check('single right click held for 120 ms on a page which cancels the context menu keeps the tab open', still_open,
          'events: ' + ', '.join(browser.run('return window.__events;') or []) if still_open else '')
    if not still_open:
        browser.switch_to(keep)
        target = open_test_page(browser, CANCEL_CONTEXT_MENU_URL)

    mouse.click(BTN_RIGHT, 0.12)
    time.sleep(0.15)
    mouse.click(BTN_RIGHT, 0.12)
    time.sleep(1.5)
    check('double right click on a page which cancels the context menu closes the tab',
          target not in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)


def check_busy_pages(browser, mouse, keep):
    # A page which is busy when a right click arrives gets the "mouseup" of that click before the context menu could
    # open and swallow it. On the page with the long task, the menu opens in time, but the timers of the page run late.
    pages = (('a page busy in "mousedown"', BUSY_MOUSEDOWN_URL),
             ('a page busy in "contextmenu"', BUSY_CONTEXT_MENU_URL),
             ('a page which starts a long task right after the press', LONG_TASK_AFTER_RIGHT_PRESS_URL))
    for page, url in pages:
        for hold_seconds, held in ((0.03, ''), (0.12, ' held for 120 ms')):
            target = open_test_page(browser, url)
            focus_page(mouse)
            mouse.click(BTN_RIGHT, hold_seconds)
            time.sleep(1.2)
            check(f'single right click{held} on {page} keeps the tab open', target in browser.handles())
            close_tab_if_open(browser, mouse, target, keep)

        target = open_test_page(browser, url)
        focus_page(mouse)
        right_clicks(mouse, 0.15)
        time.sleep(1.5)
        check(f'double right click on {page} closes the tab', target not in browser.handles())
        close_tab_if_open(browser, mouse, target, keep)


def right_clicks_with_key(mouse, keysym):
    mouse.key(keysym, True)
    try:
        time.sleep(0.1)
        right_clicks(mouse, 0.15)
        time.sleep(0.3)
    finally:
        mouse.key(keysym, False)
    time.sleep(1.2)


def shift_right_clicks(mouse):
    right_clicks_with_key(mouse, KEYSYM_SHIFT_L)


def check_key_clicks(browser, mouse, keep):
    # On Shift + right click, Firefox opens its context menu without sending "contextmenu" to the page
    for name, keysym in (('Shift', KEYSYM_SHIFT_L), ('Ctrl', KEYSYM_CONTROL_L), ('Alt', KEYSYM_ALT_L)):
        target = open_test_page(browser)
        focus_page(mouse)
        right_clicks_with_key(mouse, keysym)
        check(f'{name} + double right click closes the tab while nothing is set for it',
              target not in browser.handles())
        close_tab_if_open(browser, mouse, target, keep)


def check_own_handlers(browser, mouse, keep):
    # The content script must neither replace the page's own handlers nor depend on that property staying untouched
    target = open_test_page(browser, OWN_HANDLERS_URL)
    focus_page(mouse)
    calls = browser.run('return window.__ownHandlerCalls;')
    check("the page's own document.onmousedown and document.onmouseup handlers keep working",
          calls == ['mousedown', 'mouseup'], 'calls: ' + ', '.join(calls))

    browser.run('document.onmousedown = null; document.onmouseup = null;')
    right_clicks(mouse, 0.15)
    time.sleep(1.5)
    check('double right click closes the tab after the page reset its own handlers', target not in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)


def check_loading_pages(browser, mouse, keep):
    # A slow page can take minutes to load, and the double right click has to work in the meantime
    pages = (('a page which shows its content while it keeps loading', STALLED_IMAGE_URL, ['interactive', True]),
             ('a page which is stalled in its <head>', STALLED_HEAD_URL, ['loading', False]),
             # The clicks go to the frame, where the content script of the page around it listens
             ('a frame which still waits for its own page', LATE_FRAME_URL, ['interactive', True]))
    for name, url, expected_state in pages:
        target = open_stalled_page(browser, url)
        focus_page(mouse)
        state = browser.run('return [document.URL, document.readyState, !!document.body];')
        if state != [url] + expected_state:
            raise RuntimeError(f'Expected {name}, got {json.dumps(state)}')

        mouse.click(BTN_RIGHT)
        time.sleep(1.2)
        still_open = target in browser.handles()
        check(f'single right click on {name} keeps the tab open', still_open)
        if still_open:
            mouse.key(KEYSYM_ESCAPE)
            time.sleep(1)
        else:
            browser.switch_to(keep)
            target = open_stalled_page(browser, url)
            focus_page(mouse)

        right_clicks(mouse, 0.15)
        time.sleep(1.5)
        check(f'double right click on {name} closes the tab', target not in browser.handles())
        close_tab_if_open(browser, mouse, target, keep)


def check_rewritten_page(browser, mouse, keep):
    # document.open() erases every event listener of the document and its window; the content script has to notice
    # that and attach its listeners again
    target = open_test_page(browser)
    focus_page(mouse)
    browser.run(f'document.open(); document.write({json.dumps(TEST_PAGE)}); document.close();')
    time.sleep(0.5)
    right_clicks(mouse, 0.15)
    time.sleep(1.5)
    check('double right click closes the tab after the page rewrote itself', target not in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)


def choose_context_menu_entry(mouse, first_letter='c'):
    mouse.click(BTN_RIGHT)
    time.sleep(0.8)
    # Selects the first menu item starting with that letter: "C" is the entry "Close tab" on the pages checked here
    mouse.type_text(first_letter)
    time.sleep(0.3)
    mouse.key(KEYSYM_RETURN)
    time.sleep(1.5)


def check_context_menu_entry(browser, mouse, keep):
    # A new tab starts on about:blank, where the extension adds a "Close tab" context-menu entry
    blank = browser.new_tab()
    time.sleep(2)
    choose_context_menu_entry(mouse)
    check('"Close tab" context-menu entry on about:blank closes the tab', blank not in browser.handles())
    close_tab_if_open(browser, mouse, blank, keep)


def check_error_page(browser, mouse, keep):
    # The content script cannot run on the browser's error pages either, so they get the entry as well
    target = browser.new_tab()
    try:
        browser.cmd('POST', '/url', {'url': ERROR_PAGE_URL})
    except RuntimeError:
        pass  # WebDriver reports reaching an error page as a failed navigation
    time.sleep(2)
    choose_context_menu_entry(mouse)
    check('"Close tab" context-menu entry on a browser error page closes the tab', target not in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)


def is_online():
    try:
        with urllib.request.urlopen(RESTRICTED_DOMAIN_URL, timeout=5):
            return True
    except urllib.error.HTTPError:
        return True  # the server answered
    except OSError:
        return False


def check_restricted_domain(browser, mouse, keep):
    # The content script cannot run on Firefox's restricted domains, so they get the "Close tab" context-menu entry
    name = '"Close tab" context-menu entry on a restricted domain closes the tab'
    if not is_online():
        print(f'SKIP  {name}  (no internet access)', flush=True)
        return
    target = browser.new_tab(RESTRICTED_DOMAIN_URL)
    time.sleep(3)
    focus_page(mouse)
    choose_context_menu_entry(mouse)
    check(name, target not in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)


def open_real_site(browser, url):
    """Opens the URL in a new tab. Returns the tab and, if the site could not be reached in two attempts, the reason."""
    handle = browser.new_tab()
    state = None
    for _ in range(2):
        # Not through WebDriver's navigation command, which would wait for the page to finish loading
        browser.run(f'window.location.href = {json.dumps(url)};')
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                # An error page of the browser keeps the URL of the site, but not as its "documentURI"
                state = browser.run('return [document.documentURI, document.readyState];')
            except RuntimeError:
                continue  # the document is being replaced
            if state and state[0] != 'about:blank' and state[1] != 'loading':
                break
        if state and not state[0].startswith('about:') and state[1] != 'loading':
            # Lets the page settle, and the content script read its setting
            time.sleep(3)
            return handle, None
    return handle, f'Could not open {url}: {json.dumps(state)}'


def check_real_site(browser, mouse, keep, site):
    name = site['name']
    if site.get('kind') == 'menu-entry':
        # The content script cannot run or gets no clicks there, so the site gets the "Close tab" context-menu entry
        target = browser.new_tab(site['url'])
        time.sleep(3)
        mouse.move_to(*POINTER)
        choose_context_menu_entry(mouse)
        check(f'{name}: "Close tab" context-menu entry closes the tab', target not in browser.handles())
        close_tab_if_open(browser, mouse, target, keep)
        return

    target, failure = open_real_site(browser, site['url'])
    if failure:
        print(f'SKIP  {name}: not checked  ({failure})', flush=True)
        close_tab_if_open(browser, mouse, target, keep)
        return
    served_page = browser.run('return document.URL;')
    selector = site.get('target') or site.get('frame')
    # The window is full screen, so a position inside the page is the same position on the screen. On macOS, the toolbars
    # stay above the page there.
    position = browser.run(FIND_MIDDLE_OF_ELEMENT, [selector]) if selector else None
    if position and IS_MAC:
        page_x, page_y = browser.run('return [window.mozInnerScreenX, window.mozInnerScreenY];')
        position = [round(position[0] + page_x), round(position[1] + page_y)]
    detail = f'{served_page}, "{selector}" is not showing' if selector and not position else served_page

    mouse.move_to(*(position or POINTER))
    mouse.click(BTN_RIGHT)
    time.sleep(1.2)
    still_open = target in browser.handles()
    check(f'{name}: single right click keeps the tab open', still_open, detail)
    if still_open:
        mouse.key(KEYSYM_ESCAPE)
        time.sleep(1)
        right_clicks(mouse, 0.15)
        time.sleep(1.5)
        check(f'{name}: double right click closes the tab', target not in browser.handles(), detail)
    close_tab_if_open(browser, mouse, target, keep)


def check_real_sites(browser, mouse, keep):
    # The gesture on real sites. Whatever a site serves gets checked (a bot check, a login page and a consent screen
    # are pages too), and each result tells which page that was.
    # The tab which stays open gets the left click which focuses the window: on a real site it could follow a link.
    browser.switch_to(keep)
    focus_page(mouse)

    for site in REAL_SITES:
        try:
            check_real_site(browser, mouse, keep, site)
        except Exception as err:
            # The next sites still get checked
            check(f'{site["name"]}: could not be checked', False, str(err))
            mouse.key(KEYSYM_ESCAPE)
            for handle in browser.handles():
                if handle != keep:
                    browser.switch_to(handle)
                    browser.cmd('DELETE', '/window')
            browser.switch_to(keep)


def open_options_page(browser, first_url=None):
    # WebDriver opens moz-extension:// URLs only with MOZ_REMOTE_ALLOW_SYSTEM_ACCESS (see main). The page gets the focus,
    # so the Tab presses start at its top
    handle = browser.new_tab(first_url)
    browser.cmd('POST', '/url', {'url': OPTIONS_URL})
    time.sleep(1)  # lets the page show the saved settings
    return handle


def check_options_page(browser, mouse, keep):
    # Drive the page with the keyboard, read it through WebDriver, and check the effect: the content script must pick up
    # the saved custom value, also in a tab which was open before the change
    open_before = open_test_page(browser)
    open_options_page(browser)
    default_state = options_state('default', '500')
    _, state = wait_for_options_page(browser, default_state)
    check('options page starts on "Default" (500 ms)', state == default_state, json.dumps(state))

    mouse.type_text('\t' * TABS_TO_MAXIMUM_TIME_DROPDOWN)
    mouse.type_text('1000')  # type-ahead selects the "1000" option and fires "change"
    custom_state = options_state('custom', '1000')
    document_before_reload, state = wait_for_options_page(browser, custom_state)
    check('choosing 1000 in the dropdown selects "Custom"', state == custom_state, json.dumps(state))

    browser.cmd('POST', '/refresh', {})
    document, state = wait_for_options_page(browser, custom_state, previous_document=document_before_reload)
    check('options page still shows custom 1000 ms after a reload',
          document != document_before_reload and state == custom_state, json.dumps(state))

    browser.cmd('DELETE', '/window')  # close the options tab
    time.sleep(1)
    browser.switch_to(open_before)
    time.sleep(0.5)
    mouse.move_to(600, 450)
    right_clicks(mouse, 0.8)
    time.sleep(1.5)
    check('a tab opened before choosing custom 1000 ms follows it: right clicks 800 ms apart close it',
          open_before not in browser.handles())
    close_tab_if_open(browser, mouse, open_before, keep)

    target = open_test_page(browser)
    mouse.move_to(600, 450)
    right_clicks(mouse, 0.8)
    time.sleep(1.5)
    check('with custom 1000 ms, right clicks 800 ms apart close the tab', target not in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)


def check_done_button(browser, mouse, keep):
    # Firefox lets a page close a tab which shows nothing before it, so the tab shows a page first. Then the options page
    # stays open on "Done", as it does inside about:addons, and shows the note. Follows check_options_page, which
    # leaves the custom 1000 ms
    options_tab = open_options_page(browser, TEST_URL)
    unchanged_state = options_state('custom', '1000')
    wait_for_options_page(browser, unchanged_state)
    mouse.type_text('\t' * TABS_TO_DONE)
    mouse.type_text(' ')
    # The note shows after 100 ms, for 2.5 seconds
    shown = wait_for_text_in_page(browser, 'Your changes are saved', 2.5)
    # "Done" itself saves nothing, so the state must be unchanged
    _, state = read_options_page(browser)
    check('"Done" on the options page which stays open shows the note', shown and state == unchanged_state,
          f'note shown: {shown}, state: {json.dumps(state)}')
    # Had "Done" closed the options tab, closing the current tab would close the last one, and with it the browser
    if options_tab in browser.handles():
        browser.cmd('DELETE', '/window')  # close the options tab
        time.sleep(1)
    browser.switch_to(keep)


def choose_gesture_action(browser, mouse, keep, gesture, label, expected):
    """Choose what a gesture ('shift', ...) does on the options page, and return the state it shows then.

    Picks the option from the opened dropdown, as a user does: the page asks for the permission to reopen closed tabs
    on that change, which Firefox only allows on the user's action. `expected` is the state the page should show.
    Follows check_options_page, which leaves the custom 1000 ms.
    """
    open_options_page(browser)
    deadline = time.time() + 10
    _, state = read_options_page(browser)
    while not state and time.time() < deadline:
        time.sleep(0.5)
        _, state = read_options_page(browser)
    if not state:
        raise RuntimeError('The options page could not be read')
    current = state['gestures'][gesture]
    labels = ACTION_LABELS if gesture == 'plain' else [SAME_AS_DOUBLE_RIGHT_CLICK, *ACTION_LABELS]
    steps = labels.index(label) - labels.index(current)
    # "Reset" comes first while it shows
    mouse.type_text('\t' * (list(GESTURE_DROPDOWNS).index(gesture) + 1 + (1 if state['reset_shown'] else 0)))
    # Alt+Down opens the dropdown, the arrow keys move through its options and Enter takes one
    mouse.key(KEYSYM_ALT_L, True)
    mouse.key(KEYSYM_DOWN)
    mouse.key(KEYSYM_ALT_L, False)
    time.sleep(0.5)
    for _ in range(abs(steps)):
        mouse.key(KEYSYM_DOWN if steps > 0 else KEYSYM_UP)
        time.sleep(0.1)
    mouse.key(KEYSYM_RETURN)
    _, state = wait_for_options_page(browser, expected)
    browser.cmd('DELETE', '/window')  # close the options tab
    time.sleep(1)
    browser.switch_to(keep)
    return state


def close_with_gesture(browser, mouse, keep, url):
    handle = open_test_page(browser, url)
    focus_page(mouse)
    right_clicks(mouse, 0.15)
    time.sleep(1.5)
    if handle in browser.handles():
        raise RuntimeError(f'Double right click did not close {url}')
    browser.switch_to(keep)


def reopened_tab_urls(browser, mouse, keep, handles_before):
    """Return the URLs of the tabs which showed up since `handles_before`, and close those tabs."""
    mouse.key(KEYSYM_ESCAPE)  # the context menu which the first click opened
    urls = []
    for handle in browser.handles():
        if handle not in handles_before:
            browser.switch_to(handle)
            urls.append(browser.cmd('GET', '/url'))
            browser.cmd('DELETE', '/window')
    browser.switch_to(keep)
    return urls


def check_reopen_closed_tab(browser, mouse, keep):
    # Each closed tab gets its own URL, since the earlier checks closed many tabs with the same one
    expected = options_state('custom', '1000', shift='Reopen last closed tab')
    state = choose_gesture_action(browser, mouse, keep, 'shift', 'Reopen last closed tab', expected)
    check('choosing to reopen the last closed tab for Shift, from the opened dropdown, gets the permission',
          state == expected, json.dumps(state))

    close_with_gesture(browser, mouse, keep, f'{TEST_URL}?closed-first')
    target = open_test_page(browser)
    focus_page(mouse)
    handles_before = browser.handles()
    shift_right_clicks(mouse)
    still_open = target in browser.handles()
    urls = reopened_tab_urls(browser, mouse, keep, handles_before)
    check('Shift + double right click reopens the last closed tab and keeps the tab open',
          still_open and urls == [f'{TEST_URL}?closed-first'], json.dumps(urls))
    close_tab_if_open(browser, mouse, target, keep)

    close_with_gesture(browser, mouse, keep, f'{TEST_URL}?closed-second')
    close_with_gesture(browser, mouse, keep, f'{TEST_URL}?closed-third')
    target = open_test_page(browser)
    focus_page(mouse)
    handles_before = browser.handles()
    shift_right_clicks(mouse)
    urls = reopened_tab_urls(browser, mouse, keep, handles_before)
    check('after closing two tabs, Shift + double right click reopens only the last one',
          urls == [f'{TEST_URL}?closed-third'], json.dumps(urls))
    close_tab_if_open(browser, mouse, target, keep)

    expected = options_state('custom', '1000')
    state = choose_gesture_action(browser, mouse, keep, 'shift', SAME_AS_DOUBLE_RIGHT_CLICK, expected)
    check('setting Shift back to the double right click', state == expected, json.dumps(state))
    target = open_test_page(browser)
    focus_page(mouse)
    shift_right_clicks(mouse)
    check('then Shift + double right click closes the tab', target not in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)


def check_key_actions(browser, mouse, keep):
    # Follows check_reopen_closed_tab, which leaves the gestures at their defaults
    expected = options_state('custom', '1000', ctrl='Do nothing')
    state = choose_gesture_action(browser, mouse, keep, 'ctrl', 'Do nothing', expected)
    check('setting Ctrl to do nothing', state == expected, json.dumps(state))
    target = open_test_page(browser)
    focus_page(mouse)
    right_clicks_with_key(mouse, KEYSYM_CONTROL_L)
    check('Ctrl + double right click set to do nothing keeps the tab open', target in browser.handles())
    close_tab_if_open(browser, mouse, target, keep)

    expected = options_state('custom', '1000', ctrl='Hard reload')
    state = choose_gesture_action(browser, mouse, keep, 'ctrl', 'Hard reload', expected)
    check('setting Ctrl to hard reload the tab', state == expected, json.dumps(state))
    with HARD_RELOAD_REQUESTS_LOCK:
        HARD_RELOAD_REQUESTS.clear()
    target = open_test_page(browser, HARD_RELOAD_URL)
    focus_page(mouse)
    right_clicks_with_key(mouse, KEYSYM_CONTROL_L)
    deadline = time.time() + 5
    while True:
        with HARD_RELOAD_REQUESTS_LOCK:
            requests = list(HARD_RELOAD_REQUESTS)
        if len(requests) >= 2 or time.time() > deadline:
            break
        time.sleep(0.2)
    check('Ctrl + double right click set to hard reload the tab reloads it without the cache',
          target in browser.handles() and len(requests) == 2 and requests[1] == 'no-cache', json.dumps(requests))
    close_tab_if_open(browser, mouse, target, keep)

    expected = options_state('custom', '1000', ctrl='Hard reload', alt='Duplicate tab')
    state = choose_gesture_action(browser, mouse, keep, 'alt', 'Duplicate tab', expected)
    check('setting Alt to duplicate the tab', state == expected, json.dumps(state))
    target = open_test_page(browser)
    focus_page(mouse)
    handles_before = browser.handles()
    right_clicks_with_key(mouse, KEYSYM_ALT_L)
    still_open = target in browser.handles()
    urls = reopened_tab_urls(browser, mouse, keep, handles_before)
    check('Alt + double right click set to duplicate the tab duplicates it and keeps it open',
          still_open and urls == [TEST_URL], json.dumps(urls))
    close_tab_if_open(browser, mouse, target, keep)

    open_options_page(browser)
    wait_for_options_page(browser, expected)
    mouse.type_text('\t ')  # "Reset", the first control while it shows
    expected = options_state('custom', '1000')
    _, state = wait_for_options_page(browser, expected)
    check('"Reset" puts the gestures back to their defaults', state == expected, json.dumps(state))
    browser.cmd('DELETE', '/window')  # close the options tab
    time.sleep(1)
    browser.switch_to(keep)


def check_context_menu_entry_action(browser, mouse, keep):
    # The entry does what a double right click is set to do. Follows check_key_actions, which leaves the gestures at
    # their defaults
    expected = options_state('custom', '1000', plain='New tab')
    try:
        state = choose_gesture_action(browser, mouse, keep, 'plain', 'New tab', expected)
        check('setting the double right click to open a new tab', state == expected, json.dumps(state))
        blank = browser.new_tab()
        time.sleep(2)
        handles_before = browser.handles()
        choose_context_menu_entry(mouse, 'n')
        still_open = blank in browser.handles()
        opened = [handle for handle in browser.handles() if handle not in handles_before]
        check('context-menu entry "New tab" on about:blank opens a tab and keeps the tab open',
              still_open and len(opened) == 1, f'still open: {still_open}, opened: {len(opened)}')
        for handle in opened:
            close_tab_if_open(browser, mouse, handle, keep)
        close_tab_if_open(browser, mouse, blank, keep)
    finally:
        expected = options_state('custom', '1000')
        state = choose_gesture_action(browser, mouse, keep, 'plain', 'Close tab', expected)
        check('setting the double right click back to close the tab', state == expected, json.dumps(state))


def main():
    # Lets WebDriver open and script the options page (a moz-extension:// URL). geckodriver passes it on to Firefox, but
    # refuses it as a capability
    driver_env = {**os.environ, 'MOZ_REMOTE_ALLOW_SYSTEM_ACCESS': '1'}
    driver = subprocess.Popen(['geckodriver', '--port', str(GECKODRIVER_PORT)], env=driver_env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    browser = mouse = None
    threading.Thread(target=TEST_SERVER.serve_forever, daemon=True).start()
    try:
        wait_for_geckodriver(driver)
        browser = Browser()
        browser.install_extension()
        # Keeps the window open when a test tab closes
        browser.cmd('POST', '/url', {'url': TEST_URL})
        keep = browser.handles()[0]
        browser.cmd('POST', '/window/fullscreen', {})
        time.sleep(1.5)
        mouse = Input()

        steps = (check_real_sites,) if ARGUMENTS.sites else (
            check_clicks, check_held_clicks, check_busy_pages, check_key_clicks, check_own_handlers, check_loading_pages,
            check_rewritten_page, check_context_menu_entry, check_error_page, check_restricted_domain,
            check_options_page, check_done_button, check_reopen_closed_tab, check_key_actions,
            check_context_menu_entry_action)
        for step in steps:
            try:
                step(browser, mouse, keep)
            except Exception as err:
                check(step.__name__, False, str(err))
                browser.switch_to(keep)
    finally:
        STALLED_REQUESTS_RELEASED.set()
        if mouse:
            mouse.stop()
        if browser:
            browser.quit()
        driver.terminate()

    failed = [name for name, passed in results if not passed]
    print(f'\n{len(results) - len(failed)} passed, {len(failed)} failed')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
