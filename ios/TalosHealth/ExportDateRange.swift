import Foundation

enum ExportDateRangeError: LocalizedError {
    case invalid

    var errorDescription: String? { "Choose an end date on or after the start date." }
}

struct ExportDateRange {
    let start: Date
    let end: Date

    init(startDay: Date, endDay: Date, calendar: Calendar = .current) throws {
        let start = calendar.startOfDay(for: startDay)
        let lastDay = calendar.startOfDay(for: endDay)
        guard lastDay >= start, let end = calendar.date(byAdding: .day, value: 1, to: lastDay) else {
            throw ExportDateRangeError.invalid
        }
        self.start = start
        self.end = end
    }

    init(start: Date, endExclusive: Date) throws {
        guard endExclusive > start else { throw ExportDateRangeError.invalid }
        self.start = start
        self.end = endExclusive
    }
}
