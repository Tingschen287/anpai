import Foundation
import Testing
@testable import AnpaiShell

@Suite struct TestScratchTests {
    @Test func validatesOwnedRootAndRejectsEscapeSymlinksAndUnsafeParents() throws {
        let base = try TestScratch.directory(fallback: URL(fileURLWithPath: NSTemporaryDirectory()))
        let fixture = base.appendingPathComponent("st-" + UUID().uuidString.prefix(8), isDirectory: true)
        let home = fixture.appendingPathComponent("home", isDirectory: true)
        let anchor = home.appendingPathComponent("ai/tmp", isDirectory: true)
        let root = anchor.appendingPathComponent("run", isDirectory: true)
        let child = root.appendingPathComponent("child", isDirectory: true)
        let fm = FileManager.default
        try fm.createDirectory(at: child, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: root.path); try? fm.removeItem(at: fixture) }
        #expect(try TestScratch.validated(root.path, accountHome: home.path).path == root.path)
        #expect(try TestScratch.validatedPreferred(child, inside: root).path == child.path)
        #expect(throws: TestScratch.RootError.self) {
            try TestScratch.validated(home.path, accountHome: home.path)
        }
        #expect(throws: TestScratch.RootError.self) {
            try TestScratch.validatedPreferred(home, inside: root)
        }
        let alias = anchor.appendingPathComponent("alias", isDirectory: true)
        try fm.createSymbolicLink(at: alias, withDestinationURL: root)
        #expect(throws: TestScratch.RootError.self) {
            try TestScratch.validated(alias.path, accountHome: home.path)
        }
        let escape = root.appendingPathComponent("escape", isDirectory: true)
        try fm.createSymbolicLink(at: escape, withDestinationURL: home)
        #expect(throws: TestScratch.RootError.self) {
            try TestScratch.validatedPreferred(escape, inside: root)
        }
        let unsafe = root.appendingPathComponent("unsafe", isDirectory: true)
        let leaf = unsafe.appendingPathComponent("leaf", isDirectory: true)
        try fm.createDirectory(at: leaf, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try fm.setAttributes([.posixPermissions: 0o777], ofItemAtPath: unsafe.path)
        #expect(throws: TestScratch.RootError.self) {
            try TestScratch.validatedPreferred(leaf, inside: root)
        }
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: unsafe.path)
        let middle = root.appendingPathComponent("middle", isDirectory: true)
        try fm.createSymbolicLink(at: middle, withDestinationURL: unsafe)
        #expect(throws: TestScratch.RootError.self) {
            try TestScratch.validatedPreferred(middle.appendingPathComponent("leaf"), inside: root)
        }
        try fm.setAttributes([.posixPermissions: 0o777], ofItemAtPath: root.path)
        #expect(throws: TestScratch.RootError.self) {
            try TestScratch.validated(root.path, accountHome: home.path)
        }
    }
}
