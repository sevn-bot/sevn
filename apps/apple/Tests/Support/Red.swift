import XCTest

/// `green after Wn` gate from `.agents/agents.md` § Testing. Marked tests skip
/// unless `SEVN_RUN_MARKED=1`; `Wn.R` removes the call.
func redGate(
    _ wave: String,
    file: StaticString = #filePath,
    line: UInt = #line
) throws {
    if ProcessInfo.processInfo.environment["SEVN_RUN_MARKED"] != "1" {
        throw XCTSkip("green after \(wave)", file: file, line: line)
    }
}

/// Live tests (operator clicks, credentials) stay skipped unless `SEVN_LIVE=1`.
func liveTest(
    _ reason: String,
    file: StaticString = #filePath,
    line: UInt = #line
) throws {
    if ProcessInfo.processInfo.environment["SEVN_LIVE"] != "1" {
        throw XCTSkip("live: \(reason)", file: file, line: line)
    }
}
