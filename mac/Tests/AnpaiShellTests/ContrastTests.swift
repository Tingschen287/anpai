import Testing
@testable import AnpaiShell

struct ContrastTests {
    @Test func everyThemeHasReadableTextInLightAndDark() {
        for accent in AccentTheme.allCases {
            for dark in [false, true] {
                let ratios = accent.contrastPairs(dark: dark)
                #expect(ratios.accentInk >= 4.5, "\(accent) dark=\(dark) accent/ink")
                #expect(ratios.textOnBackground >= 4.5, "\(accent) dark=\(dark) text/background")
            }
        }
    }

    @Test func contrastDirectionDoesNotMatter() {
        #expect(abs(AccentTheme.contrast(0xFFFFFF, 0x000000) - 21) < 0.001)
        #expect(abs(AccentTheme.contrast(0x000000, 0xFFFFFF) - 21) < 0.001)
    }
}
