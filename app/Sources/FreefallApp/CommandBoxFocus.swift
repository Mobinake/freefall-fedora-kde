import AppKit

/// Puts the keyboard in the command box's ask field when the box opens.
///
/// The test Mac found that after the open shortcut the popover showed while
/// Freefall stayed in the background: nothing made the ask field first
/// responder, so typed text went elsewhere and a space pressed the gear
/// (Settings). App activation is asynchronous (and may land after the
/// popover is shown), so the focus is set now and again once the app becomes
/// active, for at most `wait` seconds.
enum CommandBoxFocus {
    static let placeholder = "Ask Freefall to do something"

    /// The ask field in `view`'s hierarchy: the editable text field with the
    /// ask placeholder, else the first editable text field.
    static func askField(in view: NSView) -> NSTextField? {
        var first: NSTextField?
        func walk(_ v: NSView) -> NSTextField? {
            if let f = v as? NSTextField, f.isEditable, !f.isHidden {
                if f.placeholderString == placeholder || f.placeholderAttributedString?.string == placeholder { return f }
                if first == nil { first = f }
            }
            for s in v.subviews { if let f = walk(s) { return f } }
            return nil
        }
        return walk(view) ?? first
    }

    /// The field is first responder: itself, or the field editor editing it.
    static func isFocused(_ field: NSTextField, in window: NSWindow) -> Bool {
        guard let r = window.firstResponder else { return false }
        if r === field { return true }
        if let editor = r as? NSTextView, editor.isFieldEditor, editor.delegate as? NSTextField === field { return true }
        return false
    }

    /// Makes `window` key and its ask field first responder. Returns true
    /// when the field has the focus.
    @discardableResult
    static func focus(_ window: NSWindow) -> Bool {
        guard let content = window.contentView else { return false }
        content.layoutSubtreeIfNeeded()
        guard let field = askField(in: content) else { return false }
        if window.isVisible { window.makeKey() }
        if !isFocused(field, in: window) { window.makeFirstResponder(field) }
        return isFocused(field, in: window)
    }

    /// Focuses now (after SwiftUI has built the field, on the next main-queue
    /// turn) and again when the app becomes active, if that comes within
    /// `wait` seconds. `isActive` and `center` are seams for tests.
    static func focusWhenReady(_ window: NSWindow, wait: TimeInterval = 2,
                               isActive: @escaping () -> Bool = { NSApp.isActive },
                               center: NotificationCenter = .default) {
        DispatchQueue.main.async { [weak window] in
            guard let window else { return }
            focus(window)
            guard !isActive() else { return }
            var token: NSObjectProtocol?
            token = center.addObserver(forName: NSApplication.didBecomeActiveNotification, object: nil,
                                       queue: .main) { [weak window] _ in
                if let token { center.removeObserver(token) }
                token = nil
                // The user went on to another window (Settings) meanwhile: leave it the keyboard.
                guard let window, NSApp.keyWindow == nil || NSApp.keyWindow === window else { return }
                focus(window)
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + wait) {
                if let t = token { center.removeObserver(t) }
                token = nil
            }
        }
    }
}
