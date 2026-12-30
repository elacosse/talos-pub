import Foundation

@main
struct DateRangeTests {
    static func main() throws {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "America/New_York")!
        let day = calendar.date(from: DateComponents(year: 2026, month: 3, day: 8, hour: 12))!
        let range = try ExportDateRange(startDay: day, endDay: day, calendar: calendar)
        precondition(range.end.timeIntervalSince(range.start) == 23 * 60 * 60, "A calendar day must respect daylight saving")
        precondition(calendar.component(.hour, from: range.start) == 0)
        precondition(calendar.component(.hour, from: range.end) == 0)
        let previous = calendar.date(byAdding: .day, value: -1, to: day)!
        do {
            _ = try ExportDateRange(startDay: day, endDay: previous, calendar: calendar)
            fatalError("A backwards date range must fail")
        } catch {}
        print("Inclusive date range and daylight-saving checks passed")
    }
}
