import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

struct BrandTests {
    private func bot(_ id: String, type: String = "worker", cli: String, model: String, effort: String,
                     brief: String = "ai/01.assets/skills/dispatch/worker-rules/SKILL.md",
                     avatar: String = "circle") throws -> AnpaiAPI.Bot {
        let object: [String: Any] = [
            "id": id,
            "name": "员工-\(id)",
            "avatar": avatar,
            "type": type,
            "mode": "oneshot",
            "executors": [["cli": cli, "model": model, "effort": effort]],
            "studio": "ai",
            "brief": brief,
            "listen": ["version": 1, "rules": []],
            "trust": "owner",
            "version": 1,
        ]
        return try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: object))
    }

    @Test func explicitAvatarTokensResolveSafelyAndRejectUntrustedStrings() {
        // Every expanded palette tint has at least 10+ vibrant choices and clears white eyes >= 3:1.
        #expect(AvatarStyle.Tint.allCases.count >= 12)
        for tint in AvatarStyle.Tint.allCases {
            #expect(AccentTheme.contrast(0xFFFFFF, tint.hex) >= 3.0, "\(tint.rawValue)")
        }

        let explicitCases: [(String, AvatarShape, AvatarStyle.Tint)] = [
            ("arch:emerald", .arch, .emerald),
            ("bloom:violet", .bloom, .violet),
            ("gem:cobalt", .gem, .cobalt),
            ("tilt:coral", .tilt, .coral),
            ("squircle:amber", .squircle, .amber),
            ("circle:teal", .circle, .lagoon),
            ("circle:rose", .circle, .rose),
            ("gem:indigo", .gem, .iris),
            ("arch:jade", .arch, .jade),
            ("bloom:clay", .bloom, .clay),
            ("tilt:plum", .tilt, .plum),
            ("squircle:slate", .squircle, .slate),
        ]
        for (token, shape, tint) in explicitCases {
            #expect(BotAvatarStyle.token(shape: shape, tint: tint) == token)
            let resolved = BotAvatarStyle.resolve(id: "orion", type: "worker", avatar: token, dark: false)
            #expect(resolved == AvatarStyle(shape: shape, fill: tint.hex, eyes: 0xFFFFFF), "\(token)")
            // Supervisors always stay neutral even if an explicit token is stored.
            #expect(BotAvatarStyle.resolve(id: "felix", type: "supervisor", avatar: token, dark: false) == .lead(dark: false))
            #expect(BotAvatarStyle.resolve(id: "felix", type: "lead", avatar: token, dark: true) == .lead(dark: true))
        }

        // Default "circle" keeps deterministic ID hashing.
        #expect(BotAvatarStyle.resolve(id: "orion", type: "worker", avatar: "circle", dark: false) == .staff(id: "orion"))

        // Untrusted paths, URLs, malformed tokens, uppercase, whitespace, and supervisor-only "rounded" all fall back safely.
        let rejected = [
            "rounded:emerald",
            "https://example.invalid/avatar.png",
            "http://127.0.0.1/a.png",
            "file:///etc/passwd",
            "/tmp/face.png",
            "data:image/png;base64,AAAA",
            "arch:../etc/passwd",
            "arch:emerald:extra",
            "Arch:emerald",
            "arch:Emerald",
            "arch:emerald ",
            " arch:emerald",
            "unknown:emerald",
            "arch:unknown",
            "",
            ":",
            "主",
        ]
        for bad in rejected {
            #expect(BotAvatarStyle.parseExplicit(bad) == nil, "should reject \(bad)")
            #expect(BotAvatarStyle.resolve(id: "orion", type: "worker", avatar: bad, dark: false) == .fallback, "bad=\(bad)")
        }
    }

    @Test func staffModelSubtitleIdentifiesAllBrandsStripsPrefixesAndOmitsDefaultAndCLI() throws {
        let cases: [(cli: String, model: String, effort: String, brand: ModelBrand, expected: String)] = [
            ("codex", "gpt-6.3-astra", "high", .openai, "gpt-6.3-astra · 高"),
            ("opencode", "jwipc/deepseek-v4.1-flash", "default", .deepseek, "deepseek-v4.1-flash"),
            ("opencode", "opencode-go/MiniMax-M4", "default", .minimax, "MiniMax-M4"),
            ("acp", "kimi-code/k3.2-flash", "high", .kimi, "k3.2-flash · 高"),
            ("opencode", "opencode/glm-5.4", "default", .glm, "glm-5.4"),
            ("grok", "grok-4.7", "default", .grok, "grok-4.7"),
            ("claude-code", "sonnet", "high", .claude, "sonnet · 高"),
            ("codex", "gpt-6.3-astra", "low", .openai, "gpt-6.3-astra · 低"),
            ("codex", "gpt-6.3-astra", "medium", .openai, "gpt-6.3-astra · 中"),
            ("codex", "gpt-6.3-astra", "xhigh", .openai, "gpt-6.3-astra · 更高"),
            ("codex", "gpt-6.3-astra", "max", .openai, "gpt-6.3-astra · 最高"),
        ]
        for item in cases {
            let member = try bot("w", cli: item.cli, model: item.model, effort: item.effort)
            let subtitle = StaffModelSubtitle.resolve(for: member)
            #expect(subtitle.brand == item.brand, "\(item.model)")
            #expect(subtitle.text == item.expected, "\(item.model)")
            #expect(!subtitle.text.contains("Codex") && !subtitle.text.contains("OpenCode") && !subtitle.text.contains("Grok"))
            #expect(!subtitle.text.contains("jwipc/") && !subtitle.text.contains("opencode/")
                    && !subtitle.text.contains("opencode-go/") && !subtitle.text.contains("kimi-code/"))
            #expect(!subtitle.text.contains("ai/01.assets"))
        }

        // Every ModelBrand generates a non-empty fitted vector path on a 12.5pt box.
        let box = CGRect(x: 0, y: 0, width: 12.5, height: 12.5)
        for brand in ModelBrand.allCases {
            let bounds = brand.path(in: box).cgPath.boundingBoxOfPath
            #expect(!bounds.isEmpty && bounds.width > 4 && bounds.height > 4, "\(brand)")
        }
    }
}
