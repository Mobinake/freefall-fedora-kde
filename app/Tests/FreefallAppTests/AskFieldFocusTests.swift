import AppKit
import SwiftUI
import Testing
@testable import FreefallApp

/// The test Mac: after the open shortcut (shift+cmd+space) the command box
/// showed, but nothing made its ask field first responder, so typed text
/// went elsewhere and a space pressed the gear. The real SwiftUI box in an
/// off-screen window (never ordered front); app activation is a seam. These
/// show the focus reaches the SwiftUI field; the shortcut and the activation
/// themselves are checked live on the test Mac (AX focus after the shortcut).
@MainActor
@Suite(.serialized) struct AskFieldFocusTests {
    func makeWindow(_ suite: String) throws -> (NSWindow, UserDefaults) {
        _ = NSApplication.shared
        let store = try #require(UserDefaults(suiteName: suite))
        store.removePersistentDomain(forName: suite)
        let state = AppState(store: store)
        state.keyIsSaved = { _ in true }
        state.chatgptSignIn = .missing
        state.status = .connected
        state.tasks = []
        let host = PopoverView(state: state, maximumHeight: 900).makeController()
        let window = NSWindow(contentViewController: host)
        return (window, store)
    }

    /// SwiftUI builds the text field on a later layout pass.
    func field(in window: NSWindow) async throws -> NSTextField {
        for _ in 0..<100 {
            window.contentView?.layoutSubtreeIfNeeded()
            if let v = window.contentView, let f = CommandBoxFocus.askField(in: v) { return f }
            try await Task.sleep(for: .milliseconds(10))
        }
        Issue.record("no ask field in the command box")
        throw CancellationError()
    }

    @Test func theAskFieldIsFirstResponderOnceTheBoxOpens() async throws {
        let suite = "ai.freefall.ask-focus-tests"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        let f = try await field(in: window)
        #expect(f.placeholderString == CommandBoxFocus.placeholder
            || f.placeholderAttributedString?.string == CommandBoxFocus.placeholder, "the ask field, not another one")
        window.makeFirstResponder(nil)  // whatever SwiftUI chose on its own: CommandBoxFocus must do it
        #expect(!CommandBoxFocus.isFocused(f, in: window))
        #expect(CommandBoxFocus.focus(window))
        #expect(CommandBoxFocus.isFocused(f, in: window))
    }

    /// Activation lands after the box is shown: the focus is set again when
    /// the app becomes active, once.
    @Test func theFocusIsSetAgainWhenTheAppBecomesActive() async throws {
        let suite = "ai.freefall.ask-focus-tests-2"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        let f = try await field(in: window)
        window.makeFirstResponder(nil)
        let center = NotificationCenter()
        CommandBoxFocus.focusWhenReady(window, wait: 2, isActive: { false }, center: center)
        #expect(!CommandBoxFocus.isFocused(f, in: window), "deferred to the next main-queue turn")
        try await Task.sleep(for: .milliseconds(50))
        #expect(CommandBoxFocus.isFocused(f, in: window))
        // Something took the focus before activation finished.
        window.makeFirstResponder(nil)
        center.post(name: NSApplication.didBecomeActiveNotification, object: nil)
        try await Task.sleep(for: .milliseconds(50))
        #expect(CommandBoxFocus.isFocused(f, in: window))
        // Only once: a later activation does not take the focus back.
        window.makeFirstResponder(nil)
        center.post(name: NSApplication.didBecomeActiveNotification, object: nil)
        try await Task.sleep(for: .milliseconds(50))
        #expect(!CommandBoxFocus.isFocused(f, in: window))
    }

    @Test func anActiveAppIsFocusedWithNoWait() async throws {
        let suite = "ai.freefall.ask-focus-tests-3"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        let f = try await field(in: window)
        window.makeFirstResponder(nil)
        let center = NotificationCenter()
        CommandBoxFocus.focusWhenReady(window, isActive: { true }, center: center)
        try await Task.sleep(for: .milliseconds(50))
        #expect(CommandBoxFocus.isFocused(f, in: window))
        window.makeFirstResponder(nil)
        center.post(name: NSApplication.didBecomeActiveNotification, object: nil)
        try await Task.sleep(for: .milliseconds(50))
        #expect(!CommandBoxFocus.isFocused(f, in: window), "no observer when the app was already active")
    }
}
