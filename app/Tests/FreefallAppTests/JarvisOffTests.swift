import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

/// The menu bar's Turn Off Jarvis: no session, no brain start, no mic, until turned back on.
@MainActor
@Test func turningJarvisOffStopsEverythingUntilItIsTurnedOn() {
    let state = onboardingState()
    state.autoStartBrain = true
    state.brainURL = "ws://127.0.0.1:8765/v1/session"
    var starts = 0
    state.ensureBrain = { _, _ in starts += 1 }  // never finishes: no real brain
    state.session = ClientSession(config: SessionConfig())

    state.setOff(true)
    #expect(state.off && state.session == nil && state.status == .off && state.wake.paused)
    #expect(!state.overlay.model.visible)
    state.connect()            // reconnect paths (mode change, retry) stay off
    state.ask("open Calculator")
    state.startListening()
    #expect(starts == 0 && state.status == .off && !state.listening && state.pendingText.isEmpty)

    // The test runner's own defaults, not the app's: no speech permission request in tests.
    UserDefaults.standard.set(false, forKey: "wakeWord")
    defer { UserDefaults.standard.removeObject(forKey: "wakeWord") }
    state.setOff(false)
    #expect(!state.off && !state.wake.paused && starts == 1 && state.status == .connecting)
}
