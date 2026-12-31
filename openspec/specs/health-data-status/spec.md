# health-data-status Specification

## Purpose

Explain health import times and historical uncertainty to dashboard users.

## Requirements

### Requirement: Per-metric last data import
The dashboard SHALL show the last data import per metric and distinguish an unknown import time from a recorded import time.

#### Scenario: One metric is older
- **WHEN** one metric has an older import than another
- **THEN** the dashboard labels each timestamp as the last data import and does not claim that an older timestamp means sync failed

#### Scenario: Sync has no changes for a metric
- **WHEN** a successful sync has no new data for a metric
- **THEN** the dashboard does not infer that the metric is stale from its last import time

### Requirement: Reconciliation uncertainty is visible
The dashboard SHALL identify metrics with incomplete deletion reconciliation and explain that past deletions may be missing.

#### Scenario: Uncertain history
- **WHEN** a metric has a reconciliation flag
- **THEN** the dashboard displays the warning without claiming that records are missing

#### Scenario: No reconciliation evidence
- **WHEN** no flag or import evidence exists for a metric
- **THEN** the dashboard does not claim that history is complete
