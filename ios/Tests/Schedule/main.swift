import Foundation

@main
struct ScheduleTests {
    static func main() throws {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "America/New_York")!
        let now = calendar.date(from: DateComponents(year: 2026, month: 3, day: 7, hour: 9))!
        let daily = SyncSchedule(frequency: .daily, hour: 8, minute: 30, weekday: 1)
        let next = daily.next(after: now, calendar: calendar)!
        precondition(calendar.component(.day, from: next) == 8)
        precondition(calendar.component(.hour, from: next) == 8)
        precondition(calendar.component(.minute, from: next) == 30)
        precondition(next.timeIntervalSince(now) == 22.5 * 3600, "Daily schedule must respect DST")
        let weekly = SyncSchedule(frequency: .weekly, hour: 8, minute: 30, weekday: 1)
        precondition(calendar.component(.weekday, from: weekly.next(after: now, calendar: calendar)!) == 1)
        let quarter = SyncSchedule(frequency: .fifteenMinutes, hour: 8, minute: 0, weekday: 1)
        precondition(quarter.next(after: now, calendar: calendar)!.timeIntervalSince(now) == 900)
        let manual = SyncSchedule(frequency: .manual, hour: 8, minute: 0, weekday: 1)
        precondition(manual.next(after: now, calendar: calendar) == nil)
        precondition(!manual.isDue(at: now, requestedAfter: now.addingTimeInterval(-1)))
        precondition(!daily.isDue(at: now, requestedAfter: now.addingTimeInterval(60)))
        precondition(daily.isDue(at: now, requestedAfter: now.addingTimeInterval(-1)))
        print("Preferred background schedule checks passed")
    }
}
