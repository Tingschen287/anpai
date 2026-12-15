/// Formats a measured turn duration for the conversation summary.
func formatTurnDuration(_ milliseconds: Int?) -> String? {
    guard let milliseconds, milliseconds >= 0 else { return nil }
    let seconds = milliseconds / 1_000
    if seconds == 0 { return "不到 1 秒" }
    let minutes = seconds / 60
    let remainder = seconds % 60
    if minutes == 0 { return "\(seconds) 秒" }
    if remainder == 0 { return "\(minutes) 分钟" }
    return "\(minutes) 分 \(remainder) 秒"
}
