// Send real mouse and keyboard input on macOS through Quartz events (CGEvent), with the commands of real_input.py
// (which does the same through GNOME's RemoteDesktop D-Bus API on Linux) and a few more keys.
//
// Requirements: macOS with the Xcode Command Line Tools (swiftc), and the Accessibility permission for the app which
// runs it (eg: Visual Studio Code or Terminal: System Settings > Privacy & Security > Accessibility). Without that
// permission macOS drops the events silently, so this stops with an error instead.
//
// Usage: swiftc -O -o real_input_mac scripts/real-input/real_input_mac.swift
//        ./real_input_mac <command> [arguments] [<command> [arguments] ...]
//        ./real_input_mac --stdin
//
// Without any command, it only checks the Accessibility permission. With --stdin, it reads the commands line by line
// (for real_input_mac.py, which verify-firefox.py imports), keeps the keys held from one line to the next, and writes
// "ok" once each line is done.
//
// Commands, run in the given order:
//
// - move X Y - move the pointer to X, Y on the screen (in points, as the browser's screenX and screenY)
// - rel DX DY - move the pointer by DX, DY
// - left - left click
// - right - right click
// - right-hold S - right click which keeps the button down for S seconds
// - esc - press Escape
// - shift-down / shift-up, ctrl-down / ctrl-up, alt-down / alt-up - press / release Shift, Control or Option
//   (released at the end in any case)
// - key NAME - press one of the keys tab, return, space, up or down
// - type TEXT - type the lowercase letters and digits of TEXT
// - sleep S - wait S seconds

import AppKit
import ApplicationServices

struct ModifierKey {
    let keyCode: CGKeyCode
    let flag: CGEventFlags
}

let modifierKeys: [String: ModifierKey] = [
    "shift": ModifierKey(keyCode: 56, flag: .maskShift),
    "ctrl": ModifierKey(keyCode: 59, flag: .maskControl),
    "alt": ModifierKey(keyCode: 58, flag: .maskAlternate)
]
let escapeKeyCode: CGKeyCode = 53
let namedKeyCodes: [String: CGKeyCode] = ["tab": 48, "return": 36, "space": 49, "up": 126, "down": 125]
// The virtual key codes of the letters and digits on an ANSI keyboard
let characterKeyCodes: [Character: CGKeyCode] = [
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14,
    "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26, "8": 28, "0": 29,
    "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46
]

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

func pause(_ seconds: Double) {
    Thread.sleep(forTimeInterval: seconds)
}

final class Input {
    private let source = CGEventSource(stateID: .hidSystemState)
    private var heldKeys: [String] = []
    // A click soon after another one of the same button, on about the same spot, gets the next click count (2 for a
    // double click), as the events of a real mouse do: the browser reads it as the "detail" of the events
    private var lastClick: (button: CGMouseButton, time: Date, location: CGPoint, count: Int64)?

    private var flags: CGEventFlags {
        var flags: CGEventFlags = []
        for key in heldKeys {
            flags.insert(modifierKeys[key]!.flag)
        }
        return flags
    }

    var location: CGPoint {
        return CGEvent(source: nil)?.location ?? .zero
    }

    private func post(_ event: CGEvent?) {
        guard let event = event else {
            fail("Could not create an input event")
        }
        event.flags = flags
        event.post(tap: .cghidEventTap)
    }

    func moveTo(_ point: CGPoint) {
        post(CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left))
        pause(0.1)
    }

    func moveBy(_ dx: Double, _ dy: Double) {
        let from = location
        moveTo(CGPoint(x: from.x + dx, y: from.y + dy))
    }

    func click(_ button: CGMouseButton, holdSeconds: Double = 0.03) {
        let point = location
        let now = Date()
        var count: Int64 = 1
        if let last = lastClick,
           last.button == button,
           now.timeIntervalSince(last.time) <= NSEvent.doubleClickInterval,
           abs(last.location.x - point.x) <= 4,
           abs(last.location.y - point.y) <= 4 {
            count = last.count + 1
        }
        lastClick = (button, now, point, count)
        let (downType, upType): (CGEventType, CGEventType) = button == .right ?
            (.rightMouseDown, .rightMouseUp) :
            (.leftMouseDown, .leftMouseUp)
        for (type, wait) in [(downType, holdSeconds), (upType, 0.0)] {
            let event = CGEvent(
                mouseEventSource: source, mouseType: type, mouseCursorPosition: point, mouseButton: button
            )
            event?.setIntegerValueField(.mouseEventClickState, value: count)
            post(event)
            pause(wait)
        }
    }

    func key(_ keyCode: CGKeyCode, character: Character? = nil) {
        for down in [true, false] {
            let event = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: down)
            if let character = character {
                // The character the key types, whatever the keyboard layout
                let text = Array(String(character).utf16)
                event?.keyboardSetUnicodeString(stringLength: text.count, unicodeString: text)
            }
            post(event)
            pause(0.02)
        }
    }

    func modifier(_ name: String, down: Bool) {
        if down {
            if !heldKeys.contains(name) {
                heldKeys.append(name)
            }
        } else {
            heldKeys.removeAll { $0 == name }
        }
        // The flags of the event tell whether the key is now down
        post(CGEvent(keyboardEventSource: source, virtualKey: modifierKeys[name]!.keyCode, keyDown: down))
        pause(0.02)
    }

    func releaseHeldKeys() {
        for name in heldKeys {
            modifier(name, down: false)
        }
    }
}

func number(_ commands: [String], _ index: Int) -> Double {
    guard index < commands.count, let value = Double(commands[index]) else {
        fail("Expected a number after \"\(commands[index - 1])\"")
    }
    return value
}

let arguments = Array(CommandLine.arguments.dropFirst())

if !AXIsProcessTrusted() {
    fail("""
    macOS drops input events from apps without the Accessibility permission. Allow the app which runs this (eg: \
    Visual Studio Code or Terminal) in System Settings > Privacy & Security > Accessibility, then run it again.
    """)
}

let input = Input()
// A key left held down would stay held on the desktop
signal(SIGINT) { _ in
    input.releaseHeldKeys()
    exit(130)
}

func run(_ commands: [String]) {
    var index = 0
    while index < commands.count {
        let command = commands[index]
        switch command {
        case "move":
            input.moveTo(CGPoint(x: number(commands, index + 1), y: number(commands, index + 2)))
            index += 3
        case "rel":
            input.moveBy(number(commands, index + 1), number(commands, index + 2))
            index += 3
        case "left":
            input.click(.left)
            index += 1
        case "right":
            input.click(.right)
            index += 1
        case "right-hold":
            input.click(.right, holdSeconds: number(commands, index + 1))
            index += 2
        case "esc":
            input.key(escapeKeyCode)
            index += 1
        case "key" where index + 1 < commands.count && namedKeyCodes[commands[index + 1]] != nil:
            input.key(namedKeyCodes[commands[index + 1]]!)
            index += 2
        case "type" where index + 1 < commands.count
                && commands[index + 1].allSatisfy({ characterKeyCodes[$0] != nil }):
            for character in commands[index + 1] {
                input.key(characterKeyCodes[character]!, character: character)
            }
            index += 2
        case "sleep":
            pause(number(commands, index + 1))
            index += 2
        default:
            let parts = command.split(separator: "-").map(String.init)
            if parts.count == 2, modifierKeys[parts[0]] != nil, parts[1] == "down" || parts[1] == "up" {
                input.modifier(parts[0], down: parts[1] == "down")
                index += 1
            } else {
                input.releaseHeldKeys()
                fail("Unknown command \"\(command)\"")
            }
        }
    }
}

if arguments == ["--stdin"] {
    while let line = readLine() {
        run(line.split(separator: " ").map(String.init))
        print("ok")
        fflush(stdout)
    }
} else {
    run(arguments)
}
input.releaseHeldKeys()
