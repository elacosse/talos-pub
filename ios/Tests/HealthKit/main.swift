import Foundation
import HealthKit

// The exporter must remain isolated away from the UI's main actor.
let _: any Actor = HealthExporter()

let start = Date(timeIntervalSince1970: 1_700_000_000)
let end = start.addingTimeInterval(60)
let formatter = ISO8601DateFormatter()
formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
let cases: [(String, HKQuantityTypeIdentifier, HKUnit, String, Double)] = [
    ("steps", .stepCount, .count(), "count", 42),
    ("walking-running-distance", .distanceWalkingRunning, .meter(), "m", 120),
    ("blood-oxygen", .oxygenSaturation, .percent(), "fraction", 0.96),
    ("heart-rate", .heartRate, HKUnit.count().unitDivided(by: .minute()), "bpm", 72),
    ("resting-heart-rate", .restingHeartRate, HKUnit.count().unitDivided(by: .minute()), "bpm", 58),
    ("heart-rate-variability", .heartRateVariabilitySDNN, .secondUnit(with: .milli), "ms", 45)
]
let exportedNames = Set(healthMetrics().map(\.name))
precondition(["heart-rate", "resting-heart-rate", "heart-rate-variability", "workout"].allSatisfy(exportedNames.contains))
for (name, identifier, unit, unitName, value) in cases {
    let type = HKObjectType.quantityType(forIdentifier: identifier)!
    let sample = HKQuantitySample(type: type, quantity: HKQuantity(unit: unit, doubleValue: value), start: start, end: end)
    let record = try convertHealthSample(sample, metric: Metric(name: name, type: type, unit: unit, unitName: unitName), formatter: formatter)
    precondition(record.id == sample.uuid.uuidString.lowercased())
    precondition(record.value == value && record.unit == unitName && record.category == nil)
    precondition(record.sourceBundleID == sample.sourceRevision.source.bundleIdentifier)
    precondition(record.start == "2023-11-14T22:13:20.000Z")
    precondition(record.end == "2023-11-14T22:14:20.000Z")
    let encoded = try JSONEncoder().encode(record)
    let object = try JSONSerialization.jsonObject(with: encoded) as! [String: Any]
    precondition(object["id"] as? String == record.id && object["unit"] as? String == unitName)
    precondition(object["value"] as? Double == value && object["source_bundle_id"] as? String == record.sourceBundleID)
}
let workout = HKWorkout(activityType: .running, start: start, end: end, duration: 50, totalEnergyBurned: HKQuantity(unit: .kilocalorie(), doubleValue: 40), totalDistance: HKQuantity(unit: .meter(), doubleValue: 200), metadata: [HKMetadataKeyIndoorWorkout: true])
let workoutMetric = healthMetrics().first { $0.name == "workout" }!
let workoutRecord = try convertHealthSample(workout, metric: workoutMetric, formatter: formatter)
let workoutObject = try JSONSerialization.jsonObject(with: JSONEncoder().encode(workoutRecord)) as! [String: Any]
precondition(workoutObject["id"] as? String == workout.uuid.uuidString.lowercased())
precondition(workoutObject["activity_type"] as? UInt == workout.workoutActivityType.rawValue)
precondition(workoutObject["duration_seconds"] as? Double == 50)
precondition(workoutObject["distance_m"] as? Double == 200)
precondition(workoutObject["active_energy_kcal"] as? Double == 40)
precondition((workoutObject["metadata"] as? [String: Any])?[HKMetadataKeyIndoorWorkout] as? Bool == true)
let otherWorkout = HKWorkout(activityType: .yoga, start: start, end: end)
let otherRecord = try convertHealthSample(otherWorkout, metric: workoutMetric, formatter: formatter)
let otherObject = try JSONSerialization.jsonObject(with: JSONEncoder().encode(otherRecord)) as! [String: Any]
precondition(otherObject["activity_type"] as? UInt == otherWorkout.workoutActivityType.rawValue)
precondition(otherObject["distance_m"] == nil && otherObject["active_energy_kcal"] == nil)
for (identifier, value) in [(HKCategoryTypeIdentifier.sleepAnalysis, 3), (.mindfulSession, 0)] {
    let type = HKObjectType.categoryType(forIdentifier: identifier)!
    let sample = HKCategorySample(type: type, value: value, start: start, end: end)
    let record = try convertHealthSample(sample, metric: Metric(name: "category", type: type, unit: nil, unitName: nil), formatter: formatter)
    precondition(record.category == value && record.value == nil && record.unit == nil)
}
let stepsType = HKObjectType.quantityType(forIdentifier: .stepCount)!
let unsupported = HKQuantitySample(type: stepsType, quantity: HKQuantity(unit: .count(), doubleValue: 1), start: start, end: end)
precondition(includeHealthSample(unsupported, since: nil))
precondition(includeHealthSample(unsupported, since: end))
precondition(!includeHealthSample(unsupported, since: end.addingTimeInterval(1)))
do {
    _ = try convertHealthSample(unsupported, metric: Metric(name: "bad", type: stepsType, unit: nil, unitName: nil), formatter: formatter)
    fatalError("An unsupported sample must fail the export")
} catch {
    precondition(!error.localizedDescription.isEmpty)
}
print("Synthetic HealthKit sample conversion passed")
if #available(iOS 18.0, macOS 15.0, *) {
    let mood = HKStateOfMind(date: start, kind: .momentaryEmotion, valence: -0.5, labels: [.happy], associations: [.work])
    let metric = Metric(name: "state-of-mind", type: HKObjectType.stateOfMindType(), unit: nil, unitName: "valence")
    let result = try convertHealthSample(mood, metric: metric, formatter: formatter)
    precondition(result.value == -0.5 && result.category == mood.kind.rawValue && result.unit == "valence")
    precondition(result.labels == mood.labels.map(\.rawValue))
    precondition(result.associations == mood.associations.map(\.rawValue))
    let encoded = try JSONEncoder().encode(result)
    let object = try JSONSerialization.jsonObject(with: encoded) as! [String: Any]
    precondition(object["labels"] as? [Int] == mood.labels.map(\.rawValue))
    precondition(object["associations"] as? [Int] == mood.associations.map(\.rawValue))
    print("State of mind conversion preserves fields")
}
