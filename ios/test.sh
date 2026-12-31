#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
test_tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/talos-health-tests.XXXXXX")
trap 'rm -rf "$test_tmp_dir"' EXIT
swiftc -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/FolderAvailability.swift ios/TalosHealth/HealthBatch.swift ios/TalosHealth/ExportDateRange.swift \
    ios/TalosHealth/ExportJournal.swift ios/TalosHealth/BatchPublisher.swift \
    ios/Tests/main.swift -o "$test_tmp_dir/folder-test"
"$test_tmp_dir/folder-test"
swiftc -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/FolderAvailability.swift ios/TalosHealth/HealthBatch.swift \
    ios/TalosHealth/ExportJournal.swift ios/TalosHealth/BatchPublisher.swift \
    ios/TalosHealth/ExportSizing.swift ios/TalosHealth/ExportDateRange.swift ios/TalosHealth/DirectOutbox.swift ios/TalosHealth/HealthExporter.swift ios/Tests/HealthKit/main.swift \
    -o "$test_tmp_dir/healthkit-test"
"$test_tmp_dir/healthkit-test"
swiftc -parse-as-library -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/ExportSizing.swift ios/TalosHealth/HealthBatch.swift ios/Tests/Sizing/main.swift \
    -o "$test_tmp_dir/sizing-test"
"$test_tmp_dir/sizing-test"
swiftc -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/ExportSizing.swift ios/Tests/Preferences/main.swift \
    -o "$test_tmp_dir/preferences-test"
"$test_tmp_dir/preferences-test"
swiftc -parse-as-library -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/SyncGate.swift ios/Tests/Concurrency/main.swift \
    -o "$test_tmp_dir/concurrency-test"
"$test_tmp_dir/concurrency-test"
swiftc -parse-as-library -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/FolderAvailability.swift ios/Tests/Folder/main.swift \
    -o "$test_tmp_dir/folder-actor-test"
"$test_tmp_dir/folder-actor-test"
swiftc -parse-as-library -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/ExportDateRange.swift ios/Tests/DateRange/main.swift \
    -o "$test_tmp_dir/date-range-test"
"$test_tmp_dir/date-range-test"
swiftc -parse-as-library -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/SyncSchedule.swift ios/Tests/Schedule/main.swift \
    -o "$test_tmp_dir/schedule-test"
"$test_tmp_dir/schedule-test"
swiftc -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/DirectOutbox.swift ios/Tests/Direct/main.swift \
    -o "$test_tmp_dir/direct-test"
"$test_tmp_dir/direct-test"
swiftc -parse-as-library -module-cache-path "$test_tmp_dir/cache" \
    ios/TalosHealth/DirectOutbox.swift ios/TalosHealth/DirectTransport.swift ios/Tests/Transport/main.swift \
    -o "$test_tmp_dir/transport-test"
"$test_tmp_dir/transport-test"
