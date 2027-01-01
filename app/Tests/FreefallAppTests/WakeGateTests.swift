import FreefallClient
import Testing
@testable import FreefallApp

@MainActor
@Suite struct WakeGateTests {
    @Test func wakeWordWorksAfterAStopButNotMidTask() {
        #expect(AppState.wakeAccepts(.paused))  // after Esc-Esc or a failed task, nothing is running
        #expect(AppState.wakeAccepts(.idle) && AppState.wakeAccepts(.listening))
        #expect(!AppState.wakeAccepts(.thinking) && !AppState.wakeAccepts(.working) && !AppState.wakeAccepts(.waiting))
    }
}
