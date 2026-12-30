import Foundation

enum SyncFrequency: String, CaseIterable, Identifiable {
    case manual, fifteenMinutes, thirtyMinutes, hourly, daily, weekly
    var id: String { rawValue }

    var title: String {
        switch self {
        case .manual: return "Manual only"
        case .fifteenMinutes: return "Every 15 minutes"
        case .thirtyMinutes: return "Every 30 minutes"
        case .hourly: return "Hourly"
        case .daily: return "Daily"
        case .weekly: return "Weekly"
        }
    }
}

struct SyncSchedule {
    let frequency: SyncFrequency
    let hour: Int
    let minute: Int
    let weekday: Int

    func isDue(at date: Date, requestedAfter: Date?) -> Bool {
        guard frequency != .manual else { return false }
        return requestedAfter.map { date >= $0 } ?? true
    }

    func next(after date: Date, calendar: Calendar = .current) -> Date? {
        switch frequency {
        case .manual: return nil
        case .fifteenMinutes: return date.addingTimeInterval(15 * 60)
        case .thirtyMinutes: return date.addingTimeInterval(30 * 60)
        case .hourly: return date.addingTimeInterval(60 * 60)
        case .daily, .weekly:
            var components = DateComponents()
            components.hour = hour
            components.minute = minute
            if frequency == .weekly { components.weekday = weekday }
            return calendar.nextDate(after: date, matching: components, matchingPolicy: .nextTime, repeatedTimePolicy: .first, direction: .forward)
        }
    }
}
