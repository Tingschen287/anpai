import AppKit
import CryptoKit
import ImageIO
import SwiftUI
import UniformTypeIdentifiers
import zlib

struct PictureError: Error, Equatable {
    let reason: String
    init(_ reason: String) { self.reason = reason }
}

struct ChatPicture: Identifiable, Sendable, Equatable {
    let id = UUID()
    let bytes: Data
    let media: String
    let thumbnail: CGImage

    static func == (lhs: Self, rhs: Self) -> Bool { lhs.id == rhs.id }
    static func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    static let limit = 4 * 1024 * 1024
    static func validateDimensions(width: Int, height: Int) throws {
        guard width > 0, height > 0 else { throw PictureError("图片尺寸不正确") }
        guard max(width, height) <= 4096 else { throw PictureError("图片长边不能超过 4096 像素") }
        guard width * height <= 16_000_000 else { throw PictureError("图片不能超过 1600 万像素") }
    }

    // ImageIO can display the first frame of an animation and tolerate bad ancillary chunks.
    private static func validatePNG(_ data: Data) throws {
        let damaged = PictureError("图片损坏或不完整")
        func integer(_ pos: Int) -> Int { data[pos..<(pos + 4)].reduce(0) { $0 * 256 + Int($1) } }
        var pos = data.startIndex + 8
        while pos + 12 <= data.endIndex {
            let length = integer(pos)
            guard length <= data.endIndex - pos - 12 else { throw damaged }
            let type = data[(pos + 4)..<(pos + 8)]
            guard !["acTL", "fcTL", "fdAT"].contains(where: { type.elementsEqual($0.utf8) }) else {
                throw PictureError("请使用静态图片")
            }
            let check = data.withUnsafeBytes { raw in
                crc32(0, raw.bindMemory(to: UInt8.self).baseAddress?.advanced(by: pos + 4 - data.startIndex), UInt32(length + 4))
            }
            guard check == integer(pos + 8 + length) else { throw damaged }
            pos += length + 12
            if type.elementsEqual("IEND".utf8) {
                guard pos == data.endIndex, length == 0 else { throw damaged }
                return
            }
        }
        throw damaged
    }

    static func decode(_ data: Data, bitmap: Bool = false) throws -> Self {
        let damaged = PictureError("图片损坏或不完整")
        // A clipboard bitmap is converted to PNG before the 4 MB rule applies to it.
        let tiffMagic = data.prefix(4) == Data([0x49, 0x49, 0x2A, 0x00]) || data.prefix(4) == Data([0x4D, 0x4D, 0x00, 0x2A])
        if !(bitmap && tiffMagic) {
            guard data.count <= limit else { throw PictureError("单张图片不能超过 4 MB") }
        }
        guard let source = CGImageSourceCreateWithData(data as CFData, nil),
              let kind = CGImageSourceGetType(source) as String?,
              kind == UTType.png.identifier || kind == UTType.jpeg.identifier ||
                (bitmap && kind == UTType.tiff.identifier) else { throw PictureError("只支持 PNG 和 JPEG 静态图片") }
        guard CGImageSourceGetCount(source) == 1 else { throw PictureError("请使用静态图片") }
        guard CGImageSourceGetStatus(source) == .statusComplete,
              let props = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
              let w = props[kCGImagePropertyPixelWidth] as? Int, let h = props[kCGImagePropertyPixelHeight] as? Int,
              w > 0, h > 0 else { throw damaged }
        try validateDimensions(width: w, height: h)
        let jpeg = kind == UTType.jpeg.identifier
        if jpeg {
            guard data.suffix(2).elementsEqual([0xff, 0xd9]) else { throw damaged }
            guard props[kCGImagePropertyDepth] as? Int == 8,
                  props[kCGImagePropertyColorModel] as? String != "CMYK" else {
                throw PictureError("请另存为普通 JPEG")
            }
        }
        if kind == UTType.png.identifier { try validatePNG(data) }
        let convert = kind == UTType.tiff.identifier || (!jpeg && (props[kCGImagePropertyOrientation] as? Int ?? 1) != 1)
        let options: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true, kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceShouldCacheImmediately: true, kCGImageSourceThumbnailMaxPixelSize: convert ? max(w,h) : 384
        ]
        guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary),
              CGImageSourceGetStatusAtIndex(source, 0) == .statusComplete else { throw damaged }
        if convert {
            let buffer = NSMutableData()
            guard let destination = CGImageDestinationCreateWithData(buffer, UTType.png.identifier as CFString, 1, nil)
                else { throw damaged }
            CGImageDestinationAddImage(destination, image, nil)
            guard CGImageDestinationFinalize(destination) else { throw damaged }
            return try decode(buffer as Data)
        }
        return Self(bytes: data, media: jpeg ? "image/jpeg" : "image/png", thumbnail: image)
    }
}

struct PictureSource: Sendable {
    let load: @Sendable () async throws -> ChatPicture

    static func file(_ url: URL) -> Self {
        fileItem(url, inline: nil)
    }

    private static func fileItem(_ url: URL?, inline: Self?) -> Self {
        Self {
            if let url, let picture = try readLocalPicture(url) { return picture }
            guard let inline else { throw PictureError("请选择本机图片") }
            return try await inline.load()
        }
    }

    // Only an unavailable file returns nil. Finder may supply an icon even for invalid files.
    private static func readLocalPicture(_ url: URL) throws -> ChatPicture? {
        guard url.isFileURL, url.host?.isEmpty != false else { return nil }
        let resolved: URL
        if (url as NSURL).isFileReferenceURL() {
            guard let path = (url as NSURL).filePathURL else { return nil }
            resolved = path.standardizedFileURL
        } else {
            resolved = url
        }
        guard resolved.isFileURL, resolved.host?.isEmpty != false else { return nil }
        // Inspect the directory entry itself, including dangling symbolic links.
        guard let attributes = try? FileManager.default.attributesOfItem(atPath: resolved.path) else { return nil }
        guard attributes[.type] as? FileAttributeType == .typeRegular else {
            throw PictureError("请选择本机图片")
        }
        let type = UTType(filenameExtension: resolved.pathExtension)
        guard type == .png || type == .jpeg else { throw PictureError("只支持 PNG 和 JPEG 静态图片") }
        guard let handle = try? FileHandle(forReadingFrom: resolved) else { return nil }
        defer { try? handle.close() }
        let picture = try ChatPicture.decode(handle.read(upToCount: ChatPicture.limit + 1) ?? Data())
        guard picture.media == type?.preferredMIMEType else { throw PictureError("图片内容与文件格式不符") }
        return picture
    }

    @MainActor private static func inlinePicture(_ item: NSPasteboardItem, type: NSPasteboard.PasteboardType) -> Self {
        let data = item.data(forType: type) ?? Data()
        let bitmap = type == .tiff
        if !bitmap, data.count > ChatPicture.limit {
            return Self { throw PictureError("单张图片不能超过 4 MB") }
        }
        let expected = UTType(type.rawValue)?.preferredMIMEType
        return Self {
            let picture = try ChatPicture.decode(data, bitmap: bitmap)
            if !bitmap, let expected, expected != picture.media { throw PictureError("图片内容与格式不符") }
            return picture
        }
    }

    // Only snapshot pasteboard items during paste or an accepted drop. Never inspect a text path.
    @MainActor static func items(_ items: [NSPasteboardItem]) -> (pictures: [Self], text: String) {
        var pictures = [Self](), text = [String]()
        let types: [NSPasteboard.PasteboardType] = [.png, .init(UTType.jpeg.identifier), .tiff]
        for item in items {
            let hasFile = item.types.contains(.fileURL)
            if !hasFile, let string = item.string(forType: .string) { text.append(string) }
            // Detached items can advertise a type without returning it from availableType.
            let type = types.first { item.types.contains($0) }
                ?? (hasFile ? nil : item.types.first { UTType($0.rawValue)?.conforms(to: .image) == true })
            guard hasFile || type != nil else { continue }
            // Count the fifth source without retaining any more pasteboard payloads.
            guard pictures.count < 4 else {
                if pictures.count == 4 { pictures.append(Self { throw PictureError("一次最多发 4 张图片") }) }
                continue
            }
            let inline = type.map { inlinePicture(item, type: $0) }
            if hasFile {
                let url = item.string(forType: .fileURL).flatMap { URL(string: $0) }
                pictures.append(fileItem(url, inline: inline))
            } else if let inline {
                pictures.append(inline)
            }
        }
        return (pictures, text.joined(separator: "\n"))
    }

    @MainActor @discardableResult
    static func receive(_ items: [NSPasteboardItem], in model: ConversationModel,
                        insert: (String) -> Void) -> Bool {
        let batch = Self.items(items)
        guard !batch.pictures.isEmpty else { return false }
        if model.canType && !batch.text.isEmpty { insert(batch.text) }
        model.addPictures(batch.pictures)
        return true
    }

    static func batch(_ sources: [Self]) async throws -> [ChatPicture] {
        guard sources.count <= 4 else { throw PictureError("一次最多发 4 张图片") }
        let jobs = sources.map { source in Task { try await source.load() } }
        defer { for job in jobs { job.cancel() } }
        var pictures = [ChatPicture]()
        for job in jobs { pictures.append(try await job.value) }
        return pictures
    }
}

@MainActor
final class PictureTextView: NSTextView {
    weak var conversation: ConversationModel?
    var editor: UUID?
    var onReturn: (() -> Void)?
    var focus: ((Bool) -> Void)?

    override func becomeFirstResponder() -> Bool {
        let result = super.becomeFirstResponder()
        if result { focus?(true) }
        return result
    }
    override func resignFirstResponder() -> Bool {
        let result = super.resignFirstResponder()
        if result { focus?(false) }
        return result
    }
    override func didChangeText() {
        super.didChangeText()
        guard let conversation, conversation.editorID == editor, conversation.canType else { return }
        conversation.draft = string
    }
    override func keyDown(with event: NSEvent) {
        if [36, 76].contains(event.keyCode), !event.modifierFlags.contains(.shift), !hasMarkedText() {
            if conversation?.editorID == editor { onReturn?() }
        } else {
            super.keyDown(with: event)
        }
    }

    func accept(_ items: [NSPasteboardItem]) -> Bool {
        guard let conversation, conversation.editorID == editor else { return false }
        return PictureSource.receive(items, in: conversation) { insertText($0, replacementRange: selectedRange()) }
    }
    // A plain text view would disable Paste for an image-only board. Don't inspect
    // the board while validating menus: only the explicit action may snapshot it.
    override func validateUserInterfaceItem(_ item: NSValidatedUserInterfaceItem) -> Bool {
        item.action == #selector(paste(_:)) || super.validateUserInterfaceItem(item)
    }
    override func validateMenuItem(_ menuItem: NSMenuItem) -> Bool {
        menuItem.action == #selector(paste(_:)) || super.validateMenuItem(menuItem)
    }
    override func paste(_ sender: Any?) {
        if !accept(NSPasteboard.general.pasteboardItems ?? []), isEditable { super.paste(sender) }
    }
    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        if event.modifierFlags.intersection(.deviceIndependentFlagsMask) == .command,
           event.charactersIgnoringModifiers == "v", window?.firstResponder === self {
            paste(nil)
            return true
        }
        return super.performKeyEquivalent(with: event)
    }

    static let imageTypes: [NSPasteboard.PasteboardType] = [
        .fileURL, .png, .tiff, .init(UTType.jpeg.identifier), .init(UTType.image.identifier),
        .init(UTType.gif.identifier), .init(UTType.heic.identifier)
    ]
    private func hasPictures(_ sender: NSDraggingInfo) -> Bool {
        sender.draggingPasteboard.availableType(from: Self.imageTypes) != nil
    }
    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        hasPictures(sender) ? .copy : super.draggingEntered(sender)
    }
    override func draggingUpdated(_ sender: NSDraggingInfo) -> NSDragOperation {
        hasPictures(sender) ? .copy : super.draggingUpdated(sender)
    }
    override func prepareForDragOperation(_ sender: NSDraggingInfo) -> Bool {
        hasPictures(sender) || super.prepareForDragOperation(sender)
    }
    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        if hasPictures(sender) { return accept(sender.draggingPasteboard.pasteboardItems ?? []) }
        return super.performDragOperation(sender)
    }
}

/// Use the same font, container padding and final empty line as the editor.
@MainActor final class PictureEditorMeasure {
    private let storage = NSTextStorage()
    private let layout = NSLayoutManager()
    private let container = NSTextContainer(size: .zero)
    private var lastText: String?
    private var lastWidth: CGFloat?
    private var height = Metrics.chatEditorMin

    init() {
        storage.addLayoutManager(layout)
        layout.addTextContainer(container)
        container.lineFragmentPadding = Metrics.chatEditorInsetX
    }

    func height(for text: String, width: CGFloat) -> CGFloat {
        guard text != lastText || width != lastWidth else { return height }
        if text != lastText {
            storage.setAttributedString(NSAttributedString(string: text, attributes: [
                .font: NSFont.systemFont(ofSize: Metrics.chatBody)
            ]))
            lastText = text
        }
        if width != lastWidth {
            container.containerSize = NSSize(width: max(1, width), height: .greatestFiniteMagnitude)
            lastWidth = width
        }
        layout.ensureLayout(for: container)
        let bottom = max(layout.usedRect(for: container).maxY, layout.extraLineFragmentRect.maxY)
        height = min(Metrics.chatEditorMax, max(Metrics.chatEditorMin, ceil(bottom + 2 * Metrics.chatEditorInsetY)))
        return height
    }
}

final class PictureScrollView: NSScrollView {
    private var updatingScroller = false

    override func reflectScrolledClipView(_ clip: NSClipView) {
        super.reflectScrolledClipView(clip)
        updateScroller()
    }

    override func layout() {
        super.layout()
        updateScroller()
    }

    private func updateScroller() {
        guard !updatingScroller else { return }
        let viewport = contentSize.height
        let overflows = viewport >= Metrics.chatEditorMax - 0.5
            && (documentView?.frame.height ?? 0) > viewport + 0.5
        guard hasVerticalScroller != overflows else { return }
        updatingScroller = true
        defer { updatingScroller = false }
        hasVerticalScroller = overflows
    }
}

struct PictureEditor: NSViewRepresentable {
    let model: ConversationModel
    @Binding var editing: Bool
    @Binding var focusSession: String?
    let onReturn: () -> Void
    @Environment(\.colorScheme) private var scheme

    func makeCoordinator() -> PictureEditorMeasure { PictureEditorMeasure() }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView: PictureScrollView, context: Context) -> CGSize? {
        guard let width = proposal.width, width.isFinite else { return nil }
        return CGSize(width: width, height: context.coordinator.height(for: model.draft, width: width))
    }

    func makeNSView(context: Context) -> PictureScrollView {
        let scroll = PictureScrollView(frame: .zero)
        scroll.drawsBackground = false
        scroll.contentView.drawsBackground = false
        scroll.borderType = .noBorder
        scroll.automaticallyAdjustsContentInsets = false
        scroll.scrollerStyle = .overlay
        scroll.autohidesScrollers = true
        scroll.hasVerticalScroller = false
        scroll.hasHorizontalScroller = false
        let view = PictureTextView(frame: scroll.contentView.bounds)
        view.isRichText = false
        view.drawsBackground = false
        view.allowsUndo = true
        view.font = .systemFont(ofSize: Metrics.chatBody)
        view.minSize = NSSize(width: 0, height: Metrics.chatEditorMin)
        view.textContainerInset = NSSize(width: 0, height: Metrics.chatEditorInsetY)
        view.isVerticallyResizable = true
        view.isHorizontallyResizable = false
        view.autoresizingMask = [.width]
        view.textContainer?.containerSize = .init(width: view.bounds.width, height: CGFloat.greatestFiniteMagnitude)
        view.textContainer?.widthTracksTextView = true
        view.textContainer?.lineFragmentPadding = Metrics.chatEditorInsetX
        view.setAccessibilityIdentifier("conversation-input")
        view.setAccessibilityLabel("消息")
        view.registerForDraggedTypes(Array(Set(view.registeredDraggedTypes + PictureTextView.imageTypes)))
        scroll.documentView = view
        return scroll
    }

    func updateNSView(_ scroll: PictureScrollView, context: Context) {
        guard let view = scroll.documentView as? PictureTextView else { return }
        view.conversation = model
        view.editor = model.editorID
        view.onReturn = onReturn
        view.focus = { editing = $0 }
        view.isEditable = model.canType
        view.isSelectable = true
        let color = NSColor(hex: ChatPalette.hex(.primary, dark: scheme == .dark))
        if view.textColor != color { view.textColor = color }
        view.insertionPointColor = color
        Self.applyDraft(model.draft, to: view)

        if let requested = focusSession, requested == model.selectedSessionID, view.isEditable {
            // The representable is inserted before AppKit attaches it to the window.
            Task { @MainActor [weak view] in
                guard let view, view.editor == model.editorID, view.isEditable,
                      focusSession == requested, model.selectedSessionID == requested,
                      let window = view.window, window.isKeyWindow, window.attachedSheet == nil else { return }
                if let field = window.firstResponder as? NSTextView, field.isFieldEditor {
                    focusSession = nil
                    return
                }
                if window.makeFirstResponder(view) { focusSession = nil }
            }
        }
    }

    /// Programmatic text changes clear this view's undo actions first so Cmd-Z never
    /// replays an action whose range the replacement invalidated.
    static func applyDraft(_ draft: String, to view: NSTextView) {
        guard !view.hasMarkedText(), view.string != draft else { return }
        view.undoManager?.removeAllActions()
        view.string = draft
    }
}

struct PicturePreview: View {
    let picture: ChatPicture
    let size: CGFloat
    var interactive = true
    @State private var showingFull = false
    @Environment(\.colorScheme) private var scheme

    private var thumbnail: some View {
        let dark = scheme == .dark
        return Image(decorative: picture.thumbnail, scale: 1)
            .resizable().scaledToFit().frame(width: size, height: size / 1.55)
            .background(ChatPalette.surface(.hover, dark: dark))
            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).strokeBorder(ChatPalette.edge(dark)))
    }

    var body: some View {
        if interactive {
            Button { showingFull = true } label: { thumbnail }
                .buttonStyle(ChatButtonStyle(radius: 10))
                .accessibilityLabel("查看大图")
                .help("查看大图")
                .sheet(isPresented: $showingFull) {
                    PictureLightbox(picture: picture)
                        .motionSheetLanding()
                }
        } else {
            thumbnail
        }
    }
}

private struct PictureLightbox: View {
    let picture: ChatPicture
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var scheme

    private var fullImage: Image {
        if let nsImage = NSImage(data: picture.bytes) {
            return Image(nsImage: nsImage)
        }
        return Image(decorative: picture.thumbnail, scale: 1)
    }

    var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            HStack {
                Text("图片预览").font(.system(size: Metrics.chatList, weight: .semibold))
                Spacer()
                SmallIconButton("xmark", help: "关闭") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier("picture-lightbox-close")
            }
            .padding(.horizontal, Space.m).padding(.vertical, Space.s)
            Hairline()
            fullImage
                .resizable()
                .scaledToFit()
                .frame(maxWidth: 760, maxHeight: 560)
                .padding(Space.m)
                .background(ChatPalette.surface(.hover, dark: dark))
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .frame(minWidth: 420, minHeight: 320)
        .background(ChatPalette.surface(.paper, dark: dark))
        .onExitCommand { dismiss() }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("picture-lightbox")
    }
}

struct HistoryPicture: View {
    let client: APIClient
    let session: String
    let ref: AnpaiAPI.ImageRef
    let size: CGFloat
    @State private var picture: ChatPicture?
    @State private var failed = false
    @State private var attempt = 0
    @State private var previewVisible = false

    var body: some View {
        LoadingSlot(owner: "\(session)-\(ref.id)-\(attempt)", reading: picture == nil && !failed) {
            if Motion.reduced {
                Image(systemName: "clock").accessibilityLabel("正在读取图片")
            } else {
                ProgressView().controlSize(.small).accessibilityLabel("正在读取图片")
            }
        } content: {
            ZStack {
                if let picture {
                    PicturePreview(picture: picture, size: size)
                        .opacity(previewVisible ? 1 : 0)
                        .animation(Motion.animation(.fade), value: previewVisible)
                        .onAppear { previewVisible = true }
                } else if failed {
                    Button { attempt += 1 } label: { Label("重新读取", systemImage: "arrow.clockwise") }
                        .buttonStyle(TextButtonStyle()).font(.caption)
                        .transition(Motion.fade)
                }
            }
        }
        .frame(width: size, height: size / 1.55)
        .animation(Motion.animation(.micro), value: failed)
        .task(id: attempt) {
            failed = false
            let result = try? await client.original(ref, session: session)
            guard !Task.isCancelled else { return }
            picture = result
            failed = result == nil
        }
    }
}
