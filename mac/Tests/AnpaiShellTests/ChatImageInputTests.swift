import AppKit
import Foundation
import ImageIO
import Testing
import UniformTypeIdentifiers
@testable import AnpaiShell

// The existing wiring fixture installs four synthetic executables in an empty PATH.
// LocalService supplies the real HTTP routes and its own temporary test runtime.
private let imageService = #"""
import json, sys, base64, zlib
from core.api.service import LocalService
from tests.core.backend.test_connector_images import ImageWiringTests, CLIS
from tests.core.backend.test_images import png, chunk

fixture = ImageWiringTests()
fixture.setUp()
try:
    cli, mode = sys.argv[1:]
    assert cli in CLIS
    fixture.lease = lambda _: None  # the window itself acquires the fence
    fixture.session(cli)
    (fixture.cwd / 'mode').write_text(mode)
    service = LocalService(fixture.dir, backend=fixture.backend).start()
    fixture.addCleanup(service.close)
    # Different dimensions and different pixels, even after normalization.
    second = png(7, 4)
    red = chunk(b'IDAT', zlib.compress((b'\0' + b'\xff\0\0' * 7) * 4))
    samples = [png(2, 3), second[:33] + red + second[-12:]]
    print(json.dumps(dict(base=service.origin, root=str(fixture.dir), session=fixture.s,
                          samples=[base64.b64encode(b).decode() for b in samples])))
    for line in sys.stdin:
        if line.strip() == 'chunked':
            (fixture.dir / 'large.png').write_bytes(png(2, 3, extra=[chunk(b'tEXt', b'key\0' + b'\xff' * 524288)]))
            print('true')
        elif line.strip() == 'report':
            print(json.dumps(fixture.received()['pictures'] if (fixture.cwd/'received').exists() else []))
        elif line.strip() == 'accept':
            (fixture.cwd / 'mode').write_text('ok')
            print('true')
finally:
    fixture.doCleanups()
"""#

private actor PictureWire: APITransport {
    let transport = APILocalTransport()
    enum Fault { case none, lostBeforeWrite, lostAfterWrite, history, badOriginal, delivered, textOnly, unknown, one, changed, rejectedUpload, unconfirmed, reversed,
                 rejectedSecondUpload, rejectedMessage, leaseFailed, failedPending, interruptedUnconfirmed }
    private var fault = Fault.none
    private(set) var uploads = 0
    private(set) var chunks = [Int]()
    private(set) var writes = [AnpaiAPI.MessageInput]()
    private(set) var keys = [String]()
    private(set) var receipt: AnpaiAPI.SessionSendReceipt?
    private(set) var reads = [String]()
    private var paused = false
    private var capabilityPaused = false
    let arrived = TestLatch()
    let release = TestLatch()
    let capabilityArrived = TestLatch()
    let capabilityRelease = TestLatch()

    func set(_ value: Fault) { fault = value }
    func hold() { paused = true }
    func holdCapability() { capabilityPaused = true }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw APIClientError.invalidRequest }
        let post = request.httpMethod == "POST"
        if post && url.path.hasSuffix("/lease/acquire"), fault == .leaseFailed {
            throw URLError(.cannotConnectToHost)
        }
        if request.httpMethod == "PUT" {
            let body = try JSONDecoder().decode([String: Data].self, from: request.httpBody ?? Data())
            chunks.append(body["data"]?.count ?? 0)
            if fault == .rejectedUpload {
                return (Data(#"{"error":{"code":"IMAGE_REJECTED"}}"#.utf8),
                        HTTPURLResponse(url: url, statusCode: 400, httpVersion: nil, headerFields: nil)!)
            }
            if fault == .rejectedSecondUpload, uploads == 2 {
                return (Data(#"{"error":{"code":"IMAGE_REJECTED","message":"图片长边超过 4096 像素，请缩小后再发","request_id":"fixture"}}"#.utf8),
                        HTTPURLResponse(url: url, statusCode: 400, httpVersion: nil, headerFields: nil)!)
            }
        }
        let send = post && url.lastPathComponent == "messages"
        if post && url.lastPathComponent == "images" { uploads += 1 }
        if send {
            writes.append(try JSONDecoder().decode(AnpaiAPI.MessageInput.self, from: request.httpBody ?? Data()))
            keys.append(request.value(forHTTPHeaderField: "Idempotency-Key") ?? "")
            if paused {
                arrived.open()
                try await release.wait()
            }
            if fault == .rejectedMessage {
                return (Data(#"{"error":{"code":"IMAGE_REJECTED","message":"这条消息的图片合计不能超过 8 MiB","request_id":"fixture"}}"#.utf8),
                        HTTPURLResponse(url: url, statusCode: 400, httpVersion: nil, headerFields: nil)!)
            }
            if fault == .changed {
                fault = .textOnly
                return (Data(#"{"error":{"code":"IMAGE_CAPABILITY_CHANGED"}}"#.utf8),
                        HTTPURLResponse(url: url, statusCode: 409, httpVersion: nil, headerFields: nil)!)
            }
            if fault == .lostBeforeWrite { throw URLError(.networkConnectionLost) }
        }
        if !post && url.lastPathComponent == "messages" {
            guard request.value(forHTTPHeaderField: "X-Anpai-Features") == "images" else { throw APIClientError.invalidRequest }
            if fault == .history { throw URLError(.networkConnectionLost) }
        }
        if url.lastPathComponent == "capability" {
            if capabilityPaused {
                capabilityArrived.open()
                try await capabilityRelease.wait()
            }
            if fault == .unknown { throw URLError(.cannotConnectToHost) }
            if fault == .textOnly || fault == .one {
                let value = fault == .one ?
                    #"{"state":"available","max_images":1,"formats":["image/png"]}"# :
                    #"{"state":"text_only","reason":"只收文字","max_images":0,"formats":["image/png"]}"#
                return (Data(value.utf8), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
            }
        } else if !post && url.deletingLastPathComponent().lastPathComponent == "images" {
            reads.append(url.lastPathComponent)
            if fault == .badOriginal { throw URLError(.cannotDecodeContentData) }
        }
        var (data, response) = try await transport.data(for: request)
        if send && response.statusCode == 201 {
            receipt = try JSONDecoder().decode(AnpaiAPI.SessionSendReceipt.self, from: data)
            if fault == .lostAfterWrite { fault = .history; throw URLError(.networkConnectionLost) }
        }
        if fault == .reversed, !post, url.lastPathComponent == "messages",
           var page = try JSONSerialization.jsonObject(with: data) as? [String: Any],
           var rows = page["items"] as? [[String: Any]] {
            for i in rows.indices {
                if var message = rows[i]["message"] as? [String: Any], let refs = message["images"] as? [Any] {
                    message["images"] = Array(refs.reversed())
                    rows[i]["message"] = message
                }
            }
            page["items"] = rows
            data = try JSONSerialization.data(withJSONObject: page)
        }
        if [.delivered, .unconfirmed, .failedPending, .interruptedUnconfirmed].contains(fault) && url.path.contains("/turns/"),
           var turn = try JSONSerialization.jsonObject(with: data) as? [String: Any] {
            switch fault {
            case .delivered: turn["delivery"] = ["state": "delivered"]
            case .unconfirmed: turn["delivery"] = ["state": "unconfirmed"]
            case .failedPending:
                turn["state"] = "failed"
                turn["delivery"] = ["state": "pending"]
            case .interruptedUnconfirmed:
                turn["state"] = "interrupted"
                turn["delivery"] = ["state": "unconfirmed"]
            default: break
            }
            data = try JSONSerialization.data(withJSONObject: turn)
        }
        return (data, response)
    }
}

private enum PictureFixtureError: Error { case serviceClosed }

/// 假服务每条回复占一行，而 `print` 把内容和换行分成两次写。
/// `availableData` 一次短读就返回，可能把换行留在管道里，下一条命令
/// 就会读到孤立的换行并解码失败。这里按字节读到换行为止。
private func pictureReply(_ handle: FileHandle) throws -> Data {
    var line = Data()
    while true {
        let byte = handle.readData(ofLength: 1)
        if byte.isEmpty { throw PictureFixtureError.serviceClosed }
        if byte[0] == UInt8(ascii: "\n") { return line }
        line.append(byte)
    }
}

@MainActor
private final class PictureFixture {
    struct Setup: Decodable {
        let base: URL, root: String, session: AnpaiAPI.Session, samples: [Data]
    }
    let process = Process(), input = Pipe(), output = Pipe(), wire = PictureWire()
    let setup: Setup
    let client: APIClient

    init(_ cli: String = "codex", mode: String = "ok") throws {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let python = ProcessInfo.processInfo.environment["ANPAI_CONTRACT_PYTHON"] ??
            root.appendingPathComponent(".venv-dev/bin/python").path
        process.executableURL = URL(fileURLWithPath: python)
        process.currentDirectoryURL = root
        process.arguments = ["-u", "-c", imageService, cli, mode]
        process.environment = ["PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"]
        process.standardInput = input
        process.standardOutput = output
        try process.run()
        setup = try JSONDecoder().decode(Setup.self, from: pictureReply(output.fileHandleForReading))
        client = try APIClient(baseURL: setup.base, tokenFile: URL(fileURLWithPath: setup.root).appendingPathComponent("run/token"), transport: wire)
    }

    func model(defaults: UserDefaults? = nil) throws -> ConversationModel {
        let value = ConversationModel(client: client, proof: HumanProofBridge(socketPath: "unused"))
        let json = #"{"id":"fixture","name":"测试","avatar":"circle","type":"worker","mode":"resident","executors":[],"studio":"fixture","brief":"fixture","listen":{"version":1,"rules":[]},"trust":"owner","version":1}"#
        var bot = try JSONDecoder().decode(AnpaiAPI.Bot.self, from: Data(json.utf8))
        bot.id = setup.session.bot_id
        value.prepareForLaunch(leadID: bot.id, defaults: defaults)
        value.bots = [bot]
        value.sessions = [setup.session]
        value.selectSession(setup.session.id, load: false)
        value.connection = .connected
        return value
    }

    func items(_ text: String? = nil) -> [NSPasteboardItem] {
        setup.samples.enumerated().map { i, data in
            let item = NSPasteboardItem()
            item.setData(data, forType: .png)
            if i == 0, let text { item.setString(text, forType: .string) }
            return item
        }
    }
    func sources() -> [PictureSource] { PictureSource.items(items()).pictures }
    func query<T: Decodable>(_ command: String, as type: T.Type) throws -> T {
        try input.fileHandleForWriting.write(contentsOf: Data((command + "\n").utf8))
        return try JSONDecoder().decode(type, from: pictureReply(output.fileHandleForReading))
    }
    func close() {
        input.fileHandleForWriting.closeFile()
        process.waitUntilExit()
    }
}

@Suite(.serialized) @MainActor
struct ChatImageInputTests {
    @Test(arguments: ["claude-code", "codex", "acp", "grok"])
    func clipboardToCLIAndReopen(_ cli: String) async throws {
        let fixture = try PictureFixture(cli)
        defer { fixture.close() }
        let model = try fixture.model()
        let question = "按顺序说明"
        let handled = PictureSource.receive(fixture.items(question), in: model) { model.draft += $0 }
        #expect(handled)
        await model.waitForPictures()
        #expect(model.canSend)
        #expect(await fixture.wire.uploads == 0)
        let hashes = fixture.setup.samples.map(ChatPicture.digest)
        #expect(model.draftPictures.map { ChatPicture.digest($0.bytes) } == hashes)
        await model.send()
        await model.waitForPolls()
        let receipt = try #require(await fixture.wire.receipt)
        #expect(receipt.message.images?.map(\.sha256) == hashes)
        #expect(try fixture.query("report", as: [[String]].self) == hashes.map { ["image/png", $0] })
        #expect(model.currentEchoes.isEmpty)
        let reopened = try fixture.model()
        #expect(await reopened.loadHistory(fixture.setup.session.id))
        let rows = reopened.history.filter { $0.outgoing }
        #expect(rows.count == 1)
        let row = try #require(rows.first)
        #expect(row.id == receipt.message.mid && row.text == question)
        #expect(row.source?.message.images == receipt.message.images)
        for ref in try #require(row.source?.message.images) {
            let image = try await reopened.client.original(ref, session: fixture.setup.session.id)
            #expect(ChatPicture.digest(image.bytes) == ref.sha256)
        }
        #expect(await fixture.wire.reads.count == 2)
    }
}

extension ChatImageInputTests {
    private func action(_ model: ConversationModel, marked: Bool = false, shift: Bool = false) -> ChatInput.Action {
        ChatInput.action(marked: marked, shift: shift, text: model.draft, hasImages: !model.draftPictures.isEmpty,
                         writable: model.canType, canSend: model.canSend)
    }

    @Test func mixedPasteDropAndBatchOrder() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        let plain = NSPasteboardItem()
        plain.setString("文字", forType: .string)
        #expect(PictureSource.items([plain]).pictures.isEmpty)
        #expect(action(m, marked: true) == .native)
        #expect(action(m, shift: true) == .native)
        let mixed = PictureSource.items(f.items("文字"))
        m.draft = mixed.text
        let fast = TestLatch()
        let samples = f.setup.samples
        let slowSource = PictureSource {
            try await fast.wait()
            return try ChatPicture.decode(samples[0])
        }
        let fastSource = PictureSource {
            let value = try ChatPicture.decode(samples[1])
            fast.open()
            return value
        }
        let first = m.addPictures([slowSource, fastSource])
        let second = m.addPictures(mixed.pictures)
        #expect(!m.canSend)
        await first?.value
        await second?.value
        #expect(m.draftPictures.map(\.bytes) == samples + samples)
        #expect(m.draft == "文字")
        let ids = m.draftPictures.map(\.id)
        m.removePicture(ids[0])
        m.removePicture(ids[2])
        m.removePicture(ids[3])
        #expect(m.draftPictures.map(\.id) == [ids[1]])
        #expect(m.draft == "文字")
        m.draft = ""
        #expect(action(m) == .send)
        m.removePicture(ids[1])
        #expect(action(m) == .ignore)
        #expect(await f.wire.uploads == 0)
        m.turns = [.init(id: "answer", sessionID: f.setup.session.id)]
        await m.addPictures(mixed.pictures)?.value
        #expect(m.draftPictures.count == 2 && action(m) == .explain)
        #expect(ChatInput.canStop(state: "running", elapsed: .seconds(1)))
    }

    @Test func rejectsWholeBatchAndPreservesPreviousSelection() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        m.draft = "原文"
        await m.addPictures([f.sources()[0]])?.value
        let before = m.draftPictures
        let bad = PictureSource { throw PictureError("第一张损坏") }
        let bad2 = PictureSource { throw PictureError("第二张损坏") }
        await m.addPictures([f.sources()[1], bad, bad2])?.value
        #expect(m.draftPictures == before && m.draft == "原文")
        #expect(m.sendBlockedReason == "第一张损坏")
        await m.addPictures(f.sources() + f.sources())?.value
        #expect(m.draftPictures == before && m.pictureIssue == "一次最多发 4 张图片")
        #expect(await f.wire.uploads == 0)
    }

    @Test func noSessionReadOnlySelectionAndReconnect() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        let session = f.setup.session.id
        m.selectSession(nil, load: false)
        m.addPictures(f.sources())
        #expect(m.sendBlockedReason == "先开始对话")
        m.selectSession(session, load: false)
        m.isReadOnly = true
        m.addPictures(f.sources())
        #expect(m.sendBlockedReason == "这个会话只读")
        #expect(!m.canSend && m.draftPictures.isEmpty)
        m.isReadOnly = false
        await m.addPictures([f.sources()[0]])?.value
        var other = f.setup.session
        other.id = "old"
        m.sessions.append(other)
        for reconnect in [false, true] {
            let entered = TestLatch(), release = TestLatch()
            let pending = m.addPictures([PictureSource {
                entered.open()
                try await release.wait()
                return try ChatPicture.decode(Data())
            }])
            try await entered.wait()
            if reconnect {
                m.connection = .unavailable
                m.connection = .connected
            } else {
                m.selectSession(other.id, load: false)
                #expect(m.draftPictures.isEmpty)
                m.selectSession(session, load: false)
            }
            release.open()
            await pending?.value
            #expect(m.pictureIssue == nil && m.draftPictures.count == 1)
        }
        #expect(!m.canSend)
        await m.refreshPictures()
        #expect(m.canSend)
        m.selectedBotID = "other"
        #expect(m.draftPictures.isEmpty)
        #expect(await f.wire.uploads == 0)
    }

    @Test func changingCapabilityLeavesBothPicturesAndText() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        await m.addPictures(f.sources())?.value
        m.draft = "原文"
        let ids = m.draftPictures.map(\.id)
        await f.wire.set(.textOnly)
        await m.send()
        #expect(m.sendBlockedReason == "只收文字" && m.draft == "原文")
        #expect(await f.wire.uploads == 0)
        await f.wire.set(.changed)
        await m.refreshPictures()
        await m.send()
        #expect(m.sendBlockedReason == "只收文字" && m.draft == "原文")
        #expect(m.draftPictures.map(\.id) == ids && m.currentEchoes.isEmpty)
        #expect(await f.wire.writes.count == 1)
        #expect(await f.wire.uploads == 2)
    }

    @Test func blockedCapabilitiesNeverFallBackToText() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        m.draft = "保留"
        await m.addPictures(f.sources())?.value
        for (fault, reason) in [(PictureWire.Fault.textOnly, "只收文字"), (.unknown, "还不能确认能否看图"), (.one, "一次最多发 1 张图片")] {
            await f.wire.set(fault)
            await m.refreshPictures()
            #expect(action(m) == .explain && !m.canSend)
            #expect(m.sendBlockedReason == reason)
            await m.send()
            #expect(m.draftPictures.count == 2 && m.draft == "保留")
        }
        #expect(await f.wire.uploads == 0)
        #expect(await f.wire.writes.isEmpty)
        for picture in m.draftPictures { m.removePicture(picture.id) }
        #expect(action(m) == .send && m.draft == "保留")
    }

    @Test func pictureOnlyDeliveryKeepsNewDraft() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        await m.addPictures(f.sources())?.value
        await f.wire.set(.delivered)
        await f.wire.hold()
        defer { f.wire.release.open() }
        let sending = Task { await m.send() }
        try await f.wire.arrived.wait()
        let echo = try #require(m.currentEchoes.first)
        #expect(m.originals[echo.id]?.map(\.bytes) == f.setup.samples)
        m.draft = "下一条"
        await m.addPictures([f.sources()[1]])?.value
        f.wire.release.open()
        await sending.value
        await m.waitForPolls()
        #expect(m.draft == "下一条" && m.draftPictures.count == 1)
        #expect(m.originals[echo.id] == nil && m.currentEchoes.isEmpty)
        let message = try #require(await f.wire.writes.first)
        #expect(message.body_ref == nil && message.images?.count == 2)
        let row = try #require(m.history.first(where: { $0.id == echo.id }))
        #expect(row.text.isEmpty && row.failedBody == nil)
        #expect(m.pictureDelivery(row)?.state == .delivered)
        #expect(m.pictureDelivery(row).flatMap(ChatInput.deliveryLine) == nil)
        let refs = try #require(row.source?.message.images)
        await f.wire.set(.badOriginal)
        await #expect(throws: URLError.self) { try await m.client.original(refs[0], session: f.setup.session.id) }
        await f.wire.set(.none)
        let restored = try await m.client.original(refs[0], session: f.setup.session.id)
        #expect(restored.bytes == f.setup.samples[0])
        #expect(await f.wire.reads == [refs[0].id, refs[0].id])
    }

    @Test func acceptedThenRejectedAndExplicitRetry() async throws {
        let f = try PictureFixture("codex", mode: "reject")
        defer { f.close() }
        let m = try f.model()
        m.draft = "说明"
        await m.addPictures(f.sources())?.value
        await m.send()
        await m.waitForPolls()
        let row = try #require(m.history.first(where: { $0.outgoing }))
        let delivery = try #require(m.pictureDelivery(row))
        #expect(delivery.state == .rejected)
        #expect(ChatInput.deliveryLine(delivery) == "图片未送达：模型拒绝看图")
        #expect(m.originals[row.id]?.map(\.bytes) == f.setup.samples)
        #expect(try f.query("accept", as: Bool.self))
        await m.retryPictures(row)
        await m.waitForPolls()
        let messages = await f.wire.writes
        try #require(messages.count == 2)
        #expect(messages[0].mid != messages[1].mid)
        #expect(messages[0].images?.map(\.id) != messages[1].images?.map(\.id))
        #expect(messages[0].images?.map(\.sha256) == messages[1].images?.map(\.sha256))
        #expect(await f.wire.uploads == 4)
    }

    @Test func disconnectAfterWriteChecksOriginalWithoutResending() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        await m.addPictures(f.sources())?.value
        await f.wire.set(.lostAfterWrite)
        await m.send()
        let echo = try #require(m.currentEchoes.first)
        #expect(echo.phase == .sendUnconfirmed && m.originals[echo.id]?.count == 2)
        await f.wire.set(.none)
        await m.verifyDelivery(echo.id)
        await m.waitForPolls()
        #expect(m.currentEchoes.isEmpty)
        #expect(m.history.filter { $0.id == echo.id }.count == 1)
        #expect(await f.wire.writes.count == 1)
        #expect(await f.wire.uploads == 2)
    }

    @Test func missingWriteRestartAndExplicitSameKeyRetry() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let m = try f.model(defaults: defaults)
        await m.addPictures(f.sources())?.value
        await f.wire.set(.lostBeforeWrite)
        await m.send()
        let echo = try #require(m.currentEchoes.first)
        let reopened = try f.model(defaults: defaults)
        #expect(await reopened.loadHistory(f.setup.session.id))
        #expect(reopened.draftPictures.isEmpty && reopened.draft.isEmpty)
        #expect(reopened.sendBlockedReason?.contains("重新添加图片") == true)
        await f.wire.set(.none)
        await m.verifyDelivery(echo.id)
        #expect(await f.wire.writes.count == 1)
        await m.retrySend(echo.id)
        await m.waitForPolls()
        let writes = await f.wire.writes
        try #require(writes.count == 2)
        #expect(writes[0].mid == writes[1].mid && writes[0].images != writes[1].images)
        #expect(writes[0].images?.map(\.sha256) == writes[1].images?.map(\.sha256))
        #expect(await Set(f.wire.keys).count == 1)
        #expect(await f.wire.uploads == 4)
    }
}

extension ChatImageInputTests {
    private func synthetic(_ type: UTType, orientation: Int = 1) throws -> Data {
        let pixels = try #require(CGContext(data: nil, width: 16, height: 8, bitsPerComponent: 8, bytesPerRow: 0,
                                           space: CGColorSpaceCreateDeviceRGB(),
                                           bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue))
        pixels.setFillColor(CGColor(red: 1, green: 0, blue: 0, alpha: 1))
        pixels.fill(CGRect(x: 0, y: 0, width: 8, height: 8))
        let bytes = NSMutableData()
        let dest = try #require(CGImageDestinationCreateWithData(bytes, type.identifier as CFString, 1, nil))
        let image = try #require(pixels.makeImage())
        CGImageDestinationAddImage(dest, image, [kCGImagePropertyOrientation: orientation] as CFDictionary)
        try #require(CGImageDestinationFinalize(dest))
        return bytes as Data
    }

    @Test func formatOrientationAndLimits() throws {
        let jpeg = try synthetic(.jpeg, orientation: 6)
        let rotated = try ChatPicture.decode(jpeg)
        #expect(rotated.thumbnail.width == 8 && rotated.thumbnail.height == 16)
        #expect(rotated.bytes == jpeg && rotated.media == "image/jpeg")
        let bitmap = try synthetic(.tiff)
        let converted = try ChatPicture.decode(bitmap, bitmap: true)
        #expect(converted.media == "image/png")
        #expect(throws: PictureError.self) { try ChatPicture.decode(bitmap) }
        #expect(throws: PictureError.self) { try ChatPicture.decode(jpeg.dropLast()) }
        #expect(throws: PictureError.self) { try ChatPicture.decode(Data("https://invalid.example/test.png".utf8)) }
        var damaged = try synthetic(.png)
        damaged[30] ^= 1
        #expect(throws: PictureError.self) { try ChatPicture.decode(damaged) }
        #expect(throws: PictureError("单张图片不能超过 4 MB")) { try ChatPicture.decode(Data(count: 4194305)) }
        try ChatPicture.validateDimensions(width: 4000, height: 4000)
        try ChatPicture.validateDimensions(width: 4096, height: 1)
        #expect(throws: PictureError.self) { try ChatPicture.validateDimensions(width: 4097, height: 1) }
        #expect(throws: PictureError.self) { try ChatPicture.validateDimensions(width: 4000, height: 4001) }
    }

    @Test func fileReferenceURLResolvesLocalImage() async throws {
        let png = try synthetic(.png)
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("anpai-reference-\(UUID().uuidString).png")
        try png.write(to: url)
        defer { try? FileManager.default.removeItem(at: url) }
        let reference = try #require((url as NSURL).fileReferenceURL())
        let picture = try await PictureSource.file(reference).load()
        #expect(picture.media == "image/png" && picture.bytes == png)
    }

    @Test func existingFilesNeverImportFinderIcons() async throws {
        let fm = FileManager.default
        let dir = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try fm.createDirectory(at: dir, withIntermediateDirectories: false)
        defer { try? fm.removeItem(at: dir) }
        let png = try synthetic(.png)
        let icon = try synthetic(.tiff)
        func source(_ url: URL) throws -> PictureSource {
            let item = NSPasteboardItem()
            item.setString(url.absoluteString, forType: .fileURL)
            item.setData(icon, forType: .tiff)
            return try #require(PictureSource.items([item]).pictures.first)
        }
        let file = dir.appendingPathComponent("photo.png")
        try png.write(to: file)
        let original = try await source(file).load()
        #expect(original.bytes == png)
        let local = PictureError("请选择本机图片")
        let link = dir.appendingPathComponent("link.png")
        try fm.createSymbolicLink(at: link, withDestinationURL: file)
        for url in [dir, link] {
            await #expect(throws: local) { try await source(url).load() }
        }
        for ext in ["pdf", "txt", "heic"] {
            let url = dir.appendingPathComponent("document." + ext)
            try png.write(to: url)
            await #expect(throws: PictureError("只支持 PNG 和 JPEG 静态图片")) { try await source(url).load() }
        }
        try synthetic(.jpeg).write(to: file)
        await #expect(throws: PictureError("图片内容与文件格式不符")) { try await source(file).load() }
        var damaged = png
        damaged[damaged.count - 1] ^= 1
        try damaged.write(to: file)
        await #expect(throws: PictureError("图片损坏或不完整")) { try await source(file).load() }
        try Data(count: ChatPicture.limit + 1).write(to: file)
        await #expect(throws: PictureError("单张图片不能超过 4 MB")) { try await source(file).load() }
        let directoryReference = try #require((dir as NSURL).fileReferenceURL())
        await #expect(throws: local) { try await PictureSource.file(directoryReference).load() }
        let deleted = try #require((file as NSURL).fileReferenceURL())
        try fm.removeItem(at: file)
        await #expect(throws: local) { try await PictureSource.file(deleted).load() }
        await #expect(throws: local) { try await source(link).load() }
    }

    @Test func missingFileIgnoresIconRepresentation() async throws {
        let item = NSPasteboardItem()
        item.setString("file:///missing/" + UUID().uuidString, forType: .fileURL)
        item.setData(Data("icns".utf8), forType: .init("com.apple.icns"))
        let source = try #require(PictureSource.items([item]).pictures.first)
        await #expect(throws: PictureError("请选择本机图片")) { try await source.load() }
    }

    @Test func invalidFileURLFallsBackToInlinePicture() async throws {
        let cases: [(UTType, NSPasteboard.PasteboardType)] = [(.png, .png), (.tiff, .tiff)]
        for (type, pasteboardType) in cases {
            for bad in ["file:///nonexistent/anpai-missing-\(UUID().uuidString).png",
                        "https://invalid.example/a.png"] {
                let item = NSPasteboardItem()
                item.setString(bad, forType: .fileURL)
                item.setData(try synthetic(type), forType: pasteboardType)
                let batch = PictureSource.items([item])
                #expect(batch.pictures.count == 1)
                let picture = try await batch.pictures[0].load()
                #expect(picture.media == "image/png")
            }
        }
    }

    @Test func invalidFileURLWithoutInlinePictureIsRejected() async throws {
        for bad in ["file:///nonexistent/anpai-missing-\(UUID().uuidString).png",
                    "https://invalid.example/a.png"] {
            let item = NSPasteboardItem()
            item.setString(bad, forType: .fileURL)
            let batch = PictureSource.items([item])
            #expect(batch.pictures.count == 1)
            do {
                _ = try await batch.pictures[0].load()
                Issue.record("a file URL without an inline picture must be rejected")
            } catch let error as PictureError {
                #expect(error.reason == "请选择本机图片")
            }
        }
    }

    @Test func pictureBlockTakesPriorityOverStalePictureIssue() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        await m.addPictures(f.sources())?.value
        await f.wire.set(.textOnly)
        await m.refreshPictures()
        #expect(m.pictureBlock == "只收文字")
        let bad = PictureSource { throw PictureError("请选择本机图片") }
        await m.addPictures([bad])?.value
        #expect(m.pictureIssue == "请选择本机图片")
        #expect(m.sendBlockedReason == "只收文字")
        #expect(ChatSessionPresentation(m).sendReason == "只收文字")
        m.draft = "继续输入"
        #expect(m.pictureIssue == nil && m.pictureBlock == "只收文字")
        await m.addPictures([bad])?.value
        #expect(m.pictureIssue == "请选择本机图片")

        await m.addPictures([f.sources()[0]])?.value
        #expect(m.pictureIssue == nil)
        await m.addPictures([bad])?.value
        #expect(m.pictureIssue == "请选择本机图片")
        for picture in m.draftPictures { m.removePicture(picture.id) }
        #expect(m.pictureIssue == nil && m.draftPictures.isEmpty)
    }

    @Test func fileDropChunkingAndMixedFailure() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        let plain = NSPasteboardItem()
        plain.setString("文字", forType: .string)
        let native = PictureSource.receive([plain], in: m) { _ in Issue.record("plain text must stay native") }
        #expect(!native)
        let bad = NSPasteboardItem()
        bad.setData(Data([0]), forType: .png)
        bad.setString("保留", forType: .string)
        PictureSource.receive([bad] + f.items(), in: m) { m.draft += $0 }
        await m.waitForPictures()
        #expect(m.draft == "保留" && m.draftPictures.isEmpty && m.pictureIssue != nil)
        #expect(try f.query("chunked", as: Bool.self))
        let url = URL(fileURLWithPath: f.setup.root).appendingPathComponent("large.png")
        let drop = NSPasteboardItem()
        drop.setString(url.absoluteString, forType: .fileURL)
        PictureSource.receive([drop], in: m) { _ in Issue.record("file paths must not become text") }
        await m.waitForPictures()
        #expect(m.draftPictures.count == 1 && m.draft == "保留")
        let image = try #require(m.draftPictures.first)
        let full = ChatPicture(bytes: Data(count: ChatPicture.limit), media: image.media, thumbnail: image.thumbnail)
        await m.addPictures([PictureSource { full }, PictureSource { full }])?.value
        #expect(m.pictureIssue == "图片合计不能超过 8 MB" && m.draftPictures == [image])
        #expect(await f.wire.uploads == 0)
        await m.send()
        await m.waitForPolls()
        #expect(await f.wire.chunks == [524288, image.bytes.count - 524288])
        #expect(await f.wire.receipt?.message.images?.first?.sha256 == ChatPicture.digest(f.setup.samples[0]))
    }

    @Test func lostReceiptRetryReuploadsAndUsesOneStoredMessage() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        await m.addPictures(f.sources())?.value
        await f.wire.set(.lostAfterWrite)
        await m.send()
        let echo = try #require(m.currentEchoes.first)
        #expect(echo.phase == .sendUnconfirmed)
        await f.wire.set(.none)
        await m.retrySend(echo.id)
        await m.waitForPolls()
        let attempts = await f.wire.writes
        try #require(attempts.count == 2)
        #expect(attempts[0].images != attempts[1].images && attempts[0].mid == attempts[1].mid)
        #expect(await Set(f.wire.keys).count == 1)
        #expect(m.currentEchoes.isEmpty && m.history.filter { $0.outgoing }.count == 1)
        #expect(m.history.first?.source?.message.images == attempts[0].images)
    }
}

extension ChatImageInputTests {
    @Test func uploadRefusalRestoresTheWholeDraft() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        m.draft = "保留这条"
        await m.addPictures(f.sources())?.value
        let before = m.draftPictures
        await f.wire.set(.rejectedUpload)
        await m.send()
        #expect(m.draftPictures == before && m.draft == "保留这条")
        #expect(m.sendBlockedReason?.contains("检查") == true)
        #expect(m.currentEchoes.isEmpty)
        #expect(await f.wire.writes.isEmpty)
    }

    @Test func mismatchedHistoryAndRestartCannotConfirmReorderedImages() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let m = try f.model(defaults: defaults)
        await m.addPictures(f.sources())?.value
        await f.wire.set(.lostAfterWrite)
        await m.send()
        let echo = try #require(m.currentEchoes.first)
        await f.wire.set(.reversed)
        await m.verifyDelivery(echo.id)
        #expect(m.currentEchoes.first?.phase == .sendUnconfirmed)
        let restarted = try f.model(defaults: defaults)
        #expect(await restarted.loadHistory(f.setup.session.id))
        #expect(restarted.sendBlockedReason?.contains("重新添加") == true)
        await f.wire.set(.none)
        #expect(await restarted.loadHistory(f.setup.session.id))
        #expect(restarted.sendBlockedReason == nil && restarted.draftPictures.isEmpty)
        #expect(await f.wire.writes.count == 1)
    }

    @Test func matchingTextCannotConfirmDifferentImageDigest() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let seed = try f.model()
        let reads = PictureDigestReads(f.wire)
        let client = try APIClient(baseURL: f.setup.base,
                                   tokenFile: URL(fileURLWithPath: f.setup.root).appendingPathComponent("run/token"),
                                   transport: reads)
        let model = ConversationModel(client: client, proof: HumanProofBridge(socketPath: "unused"))
        model.bots = seed.bots
        model.sessions = seed.sessions
        model.selectedBotID = seed.selectedBotID
        model.selectSession(f.setup.session.id, load: false)
        model.connection = .connected
        model.draft = "同一段正文"
        await model.addPictures(f.sources())?.value
        await f.wire.set(.lostAfterWrite)
        await model.send()
        let echo = try #require(model.currentEchoes.first)
        let receipt = try #require(await f.wire.receipt)
        let hashes = f.setup.samples.map(ChatPicture.digest)
        #expect(echo.text == "同一段正文" && receipt.message.images?.map(\.sha256) == hashes)

        await f.wire.set(.none)
        await model.verifyDelivery(echo.id)
        #expect(await reads.replacedDigests == 1)
        #expect(model.currentEchoes.first?.phase == .sendUnconfirmed)
        #expect(!model.history.contains { $0.id == echo.id })

        await reads.preserveDigest()
        await model.verifyDelivery(echo.id)
        await model.waitForPolls()
        #expect(model.currentEchoes.isEmpty)
        let stored = try #require(model.history.first { $0.id == echo.id })
        #expect(stored.text == echo.text && stored.source?.message.images?.map(\.sha256) == hashes)
        #expect(await f.wire.writes.count == 1)
        #expect(await f.wire.uploads == 2)
    }

    @Test func unconfirmedDeliveryOnlyChecksTheTurn() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        await m.addPictures(f.sources())?.value
        await f.wire.set(.unconfirmed)
        await m.send()
        await m.waitForPolls()
        let row = try #require(m.history.first(where: { $0.outgoing }))
        #expect(m.pictureDelivery(row).flatMap(ChatInput.deliveryLine) == "图片送达未确认")
        await f.wire.set(.delivered)
        await m.verifyPictures(row)
        #expect(m.pictureDelivery(row)?.state == .delivered)
        #expect(await f.wire.writes.count == 1)
        #expect(await f.wire.uploads == 2)
    }
}

extension ChatImageInputTests {
    @Test func retryAfterDowngradeKeepsOriginalRequestAndSkipsUpload() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        await m.addPictures(f.sources())?.value
        await f.wire.set(.lostBeforeWrite)
        await m.send()
        let echo = try #require(m.currentEchoes.first)
        await f.wire.set(.textOnly)
        await m.retrySend(echo.id)
        #expect(m.pictureIssue == "只收文字")
        #expect(m.currentEchoes.first?.phase == .sendUnconfirmed)
        #expect(m.originals[echo.id]?.count == 2)
        #expect(await f.wire.writes.count == 1)
        #expect(await f.wire.uploads == 2)
    }
}

extension ChatImageInputTests {
    @Test func invalidDropRejectsTheBatchWithoutImportingPaths() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        m.draft = "原文"
        let invalid = NSPasteboardItem()
        invalid.setData(f.setup.samples[0], forType: .init(UTType.jpeg.identifier))
        let remote = NSPasteboardItem()
        remote.setString("https://invalid.example/a.png", forType: .fileURL)
        for item in [invalid, remote] {
            PictureSource.receive(f.items() + [item], in: m) { _ in Issue.record("unexpected text") }
            await m.waitForPictures()
            #expect(m.draft == "原文" && m.draftPictures.isEmpty && m.pictureIssue != nil)
        }
        #expect(await f.wire.uploads == 0)
    }
}

private final class UndoTextView: NSTextView {
    var manager: UndoManager!
    override var undoManager: UndoManager! {
        get { manager }
        set { manager = newValue }
    }
}

extension ChatImageInputTests {
    @Test func programmaticDraftReplacementClearsUndoActions() throws {
        let storage = NSTextStorage()
        let layout = NSLayoutManager()
        let container = NSTextContainer(size: NSSize(width: 300, height: 1000))
        layout.addTextContainer(container)
        storage.addLayoutManager(layout)
        let view = UndoTextView(frame: NSRect(x: 0, y: 0, width: 300, height: 100), textContainer: container)
        view.isRichText = false
        view.isEditable = true
        view.allowsUndo = true
        view.manager = UndoManager()
        view.insertText("草稿", replacementRange: NSRange(location: 0, length: 0))
        #expect(view.string == "草稿" && view.undoManager.canUndo)
        PictureEditor.applyDraft("", to: view)
        #expect(view.string.isEmpty)
        #expect(!view.undoManager.canUndo)
        view.undoManager.undo()
        #expect(view.string.isEmpty)
    }

    @Test func clipboardTIFFConvertsToPNGBeforeSizeLimit() async throws {
        func raster(_ type: UTType, width: Int, height: Int, noise: Bool) throws -> Data {
            let context = try #require(CGContext(
                data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: width * 4,
                space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue))
            if noise {
                let pixels = try #require(context.data).bindMemory(to: UInt8.self, capacity: width * height * 4)
                var state: UInt32 = 2463534242
                for i in stride(from: 0, to: width * height * 4, by: 4) {
                    state = state &* 1664525 &+ 1013904223
                    pixels[i] = UInt8(truncatingIfNeeded: state >> 24)
                    pixels[i + 1] = UInt8(truncatingIfNeeded: state >> 16)
                    pixels[i + 2] = UInt8(truncatingIfNeeded: state >> 8)
                    pixels[i + 3] = 255
                }
            } else {
                context.setFillColor(CGColor(red: 0.1, green: 0.5, blue: 1, alpha: 1))
                context.fill(CGRect(x: 0, y: 0, width: width, height: height))
            }
            let output = NSMutableData()
            let destination = try #require(CGImageDestinationCreateWithData(output, type.identifier as CFString, 1, nil))
            CGImageDestinationAddImage(destination, try #require(context.makeImage()), nil)
            try #require(CGImageDestinationFinalize(destination))
            return output as Data
        }

        let largeTIFF = try raster(.tiff, width: 1600, height: 1000, noise: false)
        #expect(largeTIFF.count > ChatPicture.limit)
        let converted = try ChatPicture.decode(largeTIFF, bitmap: true)
        #expect(converted.media == "image/png" && converted.bytes.count <= ChatPicture.limit)
        let item = NSPasteboardItem()
        item.setData(largeTIFF, forType: .tiff)
        let batch = PictureSource.items([item])
        #expect(batch.pictures.count == 1)
        let picture = try await batch.pictures[0].load()
        #expect(picture.media == "image/png" && picture.bytes.count <= ChatPicture.limit)

        let noisyTIFF = try raster(.tiff, width: 1200, height: 1200, noise: true)
        #expect(noisyTIFF.count > ChatPicture.limit)
        let noisy = NSPasteboardItem()
        noisy.setData(noisyTIFF, forType: .tiff)
        let rejected = PictureSource.items([noisy])
        do {
            _ = try await rejected.pictures[0].load()
            Issue.record("a TIFF that converts over 4 MB must be rejected")
        } catch let error as PictureError {
            #expect(error.reason == "单张图片不能超过 4 MB")
        }
    }

    @Test func serviceImageRejectionNamesPictureAndReason() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        m.draft = "保留"
        await m.addPictures(f.sources())?.value
        await f.wire.set(.rejectedSecondUpload)
        await m.send()
        #expect(m.draftPictures.count == 2 && m.draft == "保留")
        #expect(m.sendBlockedReason == "第 2 张图片未通过检查：图片长边超过 4096 像素，请缩小后再发")
        #expect(m.currentEchoes.isEmpty)
        #expect(await f.wire.writes.isEmpty)
        await f.wire.set(.rejectedMessage)
        await m.send()
        #expect(m.draftPictures.count == 2 && m.draft == "保留")
        #expect(m.sendBlockedReason == "图片未通过检查：这条消息的图片合计不能超过 8 MiB")
        #expect(m.currentEchoes.isEmpty)
        #expect(await f.wire.writes.count == 1)
    }

    @Test func retryPicturesSuccessReleasesOldOriginalsAndHidesButton() async throws {
        let f = try PictureFixture("codex", mode: "reject")
        defer { f.close() }
        let m = try f.model()
        m.draft = "说明"
        await m.addPictures(f.sources())?.value
        await m.send()
        await m.waitForPolls()
        let row = try #require(m.history.first(where: { $0.outgoing }))
        #expect(m.originals[row.id]?.count == 2)
        #expect(m.showsPictureRetry(row))
        #expect(try f.query("accept", as: Bool.self))
        await m.retryPictures(row)
        await m.waitForPolls()
        #expect(m.originals[row.id] == nil)
        #expect(!m.showsPictureRetry(row))
        let writes = await f.wire.writes
        #expect(writes.count == 2)
        await m.retryPictures(row)
        #expect(await f.wire.writes.count == 2)
    }

    @Test func failedOrInterruptedPendingDeliveryReleasesOriginals() async throws {
        for fault in [PictureWire.Fault.failedPending, .interruptedUnconfirmed] {
            let f = try PictureFixture()
            let m = try f.model()
            await m.addPictures(f.sources())?.value
            await f.wire.set(fault)
            await m.send()
            await m.waitForPolls()
            let row = try #require(m.history.first(where: { $0.outgoing }))
            #expect(m.originals[row.id] == nil)
            f.close()
        }
    }

    @Test func failedCapabilityReadOffersRetryWithReason() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        await m.addPictures(f.sources())?.value
        await f.wire.set(.unknown)
        await m.refreshPictures()
        #expect(!m.canSend)
        #expect(m.sendBlockedReason == "还不能确认能否看图")
        #expect(m.canRetryPictureCapability)
        #expect(m.pictureCapabilityFailure == "连不上本机服务")
        await m.retryPictureCapability()
        #expect(m.pictureCapabilityFailure == "连不上本机服务")
        await f.wire.set(.none)
        await m.retryPictureCapability()
        #expect(m.canSend && m.sendBlockedReason == nil && !m.canRetryPictureCapability)
        #expect(m.pictureCapabilityFailure == nil)
    }

    @Test func importsCannotGoNegativeAfterEditorReset() async throws {
        let f = try PictureFixture()
        defer {
            f.wire.capabilityRelease.open()
            f.close()
        }
        let m = try f.model()
        await f.wire.holdCapability()
        let first = m.addPictures(f.sources())
        try await f.wire.capabilityArrived.wait()
        m.connection = .unavailable
        m.connection = .connected
        f.wire.capabilityRelease.open()
        await first?.value
        let entered = TestLatch(), release = TestLatch()
        let second = m.addPictures([PictureSource {
            entered.open()
            try await release.wait()
            return try ChatPicture.decode(f.setup.samples[0])
        }])
        try await entered.wait()
        #expect(m.sendBlockedReason == "正在检查图片")
        release.open()
        await second?.value
        #expect(m.pictureIssue == nil)
    }

    @Test func decodedPictureDuringSwitchOrReconnectLandsInItsOriginalDraft() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        let session = f.setup.session.id
        var other = f.setup.session
        other.id = "other-session"
        m.sessions.append(other)
        for reconnect in [false, true] {
            let entered = TestLatch(), release = TestLatch()
            let pending = m.addPictures([PictureSource {
                entered.open()
                try await release.wait()
                return try ChatPicture.decode(f.setup.samples[0])
            }])
            try await entered.wait()
            if reconnect {
                m.connection = .unavailable
                m.connection = .connected
            } else {
                m.selectSession(other.id, load: false)
            }
            release.open()
            await pending?.value
            if !reconnect {
                #expect(m.draftPictures.isEmpty)
                m.selectSession(session, load: false)
            }
            #expect(m.draftPictures.map(\.bytes) == [f.setup.samples[0]])
            for picture in m.draftPictures { m.removePicture(picture.id) }
        }
        #expect(await f.wire.uploads == 0)
    }

    @Test func acquireFailureKeepsPicturesAndReportsLeaseReason() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let m = try f.model()
        m.draft = "保留"
        await m.addPictures(f.sources())?.value
        await f.wire.set(.leaseFailed)
        await m.send()
        #expect(m.draftPictures.count == 2 && m.draft == "保留")
        #expect(m.currentEchoes.isEmpty)
        #expect(m.sendBlockedReason == "这段对话暂时发不了消息")
        #expect(await f.wire.uploads == 0)
    }

    @Test func restartWarningClearsAfterVerifiedAbsentHistory() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let m = try f.model(defaults: defaults)
        await m.addPictures(f.sources())?.value
        await f.wire.set(.lostBeforeWrite)
        await m.send()
        let first = try f.model(defaults: defaults)
        #expect(await first.loadHistory(f.setup.session.id))
        #expect(first.sendBlockedReason?.contains("重新添加图片") == true)
        let second = try f.model(defaults: defaults)
        #expect(await second.loadHistory(f.setup.session.id))
        #expect(second.sendBlockedReason == nil && second.restartIssueNotice == nil)
    }

    @Test func unverifiableRestartWarningCanBeDismissed() async throws {
        let f = try PictureFixture()
        defer { f.close() }
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let m = try f.model(defaults: defaults)
        await m.addPictures(f.sources())?.value
        await f.wire.set(.lostBeforeWrite)
        await m.send()
        let offline = try f.model(defaults: defaults)
        await f.wire.set(.history)
        #expect(await offline.loadHistory(f.setup.session.id) == false)
        #expect(offline.canDismissRestartIssue)
        #expect(offline.sendBlockedReason?.contains("重新添加图片") == true)
        offline.dismissRestartIssue()
        #expect(offline.sendBlockedReason == nil && !offline.canDismissRestartIssue)
        await f.wire.set(.none)
        let fresh = try f.model(defaults: defaults)
        #expect(await fresh.loadHistory(f.setup.session.id))
        #expect(fresh.sendBlockedReason == nil)
    }
}


/// Keeps every field of the synthesized history receipt except the second image's digest.
private actor PictureDigestReads: APITransport {
    let base: PictureWire
    private var replaceDigest = true
    private(set) var replacedDigests = 0

    init(_ base: PictureWire) { self.base = base }
    func preserveDigest() { replaceDigest = false }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { try await base.socket(for: request) }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let (data, response) = try await base.data(for: request)
        guard replaceDigest, request.httpMethod == "GET", request.url?.lastPathComponent == "messages",
              var page = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              var rows = page["items"] as? [[String: Any]] else { return (data, response) }
        for index in rows.indices {
            guard var message = rows[index]["message"] as? [String: Any],
                  var images = message["images"] as? [[String: Any]], images.count == 2 else { continue }
            images[1]["sha256"] = String(repeating: "0", count: 64)
            message["images"] = images
            rows[index]["message"] = message
            replacedDigests += 1
        }
        page["items"] = rows
        return (try JSONSerialization.data(withJSONObject: page), response)
    }
}
