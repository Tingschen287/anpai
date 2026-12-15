import Foundation
import Testing
@testable import AnpaiShell

struct TurnDurationTests {
    @Test func formatsMeasuredTimeByTruncatingToWholeSeconds() {
        #expect(formatTurnDuration(nil) == nil)
        #expect(formatTurnDuration(-1) == nil)
        #expect(formatTurnDuration(0) == "不到 1 秒")
        #expect(formatTurnDuration(999) == "不到 1 秒")
        #expect(formatTurnDuration(1_000) == "1 秒")
        #expect(formatTurnDuration(59_999) == "59 秒")
        #expect(formatTurnDuration(60_999) == "1 分钟")
        #expect(formatTurnDuration(72_400) == "1 分 12 秒")
        #expect(formatTurnDuration(120_000) == "2 分钟")
    }

    @Test func decodesOldAndPartialTurnRecordsWithoutInventingTime() throws {
        let decoder = JSONDecoder()
        let old = try decoder.decode(AnpaiAPI.SessionTurn.self, from: Data("""
            {"id":"turn","session_id":"session","state":"succeeded","started_at":"2026-11-09T00:00:00Z"}
            """.utf8))
        let partial = try decoder.decode(AnpaiAPI.SessionTurn.self, from: Data("""
            {"id":"turn","session_id":"session","state":"failed","started_at":"2026-11-09T00:00:00Z",
             "duration_ms":70000,"duration_source":"native"}
            """.utf8))
        #expect(old.ended_at == nil)
        #expect(old.duration_source == nil)
        #expect(formatTurnDuration(old.duration_ms) == nil)
        #expect(partial.ended_at == nil)
        #expect(partial.duration_source == "native")
        #expect(partial.duration_ms == 70_000)
    }

    @Test func timedStreamAndTurnQueryDecodeTheSameFields() throws {
        let decoder = JSONDecoder()
        let query = try decoder.decode(AnpaiAPI.SessionTurn.self, from: Data("""
            {"id":"turn","session_id":"session","state":"succeeded","started_at":"2026-11-09T00:00:00Z",
             "ended_at":"2026-11-09T00:01:12.400Z","duration_ms":72400,"duration_source":"service"}
            """.utf8))
        let stream = try decoder.decode(AnpaiAPI.StreamEvent.self, from: Data("""
            {"version":1,"epoch":"fixture","seq":1,"type":"session.turn_event","data":{
             "session_id":"session","turn_id":"turn","kind":"done","late":false,"payload":{},
             "ended_at":"2026-11-09T00:01:12.400Z","duration_ms":72400,"duration_source":"service"}}
            """.utf8))
        guard case .turn(let event) = stream.payload else {
            Issue.record("Expected a turn event")
            return
        }
        #expect(event.session_id == query.session_id)
        #expect(event.turn_id == query.id)
        #expect(event.ended_at == query.ended_at)
        #expect(event.duration_ms == query.duration_ms)
        #expect(event.duration_source == query.duration_source)
        #expect(formatTurnDuration(query.duration_ms) == "1 分 12 秒")
    }

    @Test func verifiedInterruptCarriesTheSettledTurnOnTheSessionStateEvent() throws {
        let stream = try JSONDecoder().decode(AnpaiAPI.StreamEvent.self, from: Data("""
            {"version":1,"epoch":"fixture","seq":2,"type":"session.state","data":{
             "id":"session","bot_id":"bot","bot_version":1,"cli":"fixture","cli_session_id":"native",
             "state":"idle","origin":"human","workdir":"fixture","started_at":"2026-11-09T00:00:00Z",
             "interrupted_turn":{"id":"turn","session_id":"session","state":"interrupted",
             "started_at":"2026-11-09T00:00:00Z","ended_at":"2026-11-09T00:00:04.250Z",
             "duration_ms":4250,"duration_source":"service"}}}
            """.utf8))
        guard case .session(let session) = stream.payload else {
            Issue.record("Expected a session state event")
            return
        }
        let turn = try #require(session.interrupted_turn)
        #expect(turn.session_id == session.id)
        #expect(turn.state == "interrupted")
        #expect(formatTurnDuration(turn.duration_ms) == "4 秒")
    }
}
