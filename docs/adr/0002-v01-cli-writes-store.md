# ADR-0002: v0.1 CLI mutates desired state in the store directly (no REST yet)

Status: accepted · Date: 2026-07-18

ARCHITECTURE.md §3 describes the CLI as a thin client of the REST API. The REST API is a
v0.2 deliverable (§10). For v0.1 the CLI reads and writes the SQLite store directly:
task submission inserts rows; pause/resume/cancel set the run's `desired_state` column;
the daemon's supervisors reconcile desired state on their watch loop.

This is the control-plane pattern in its purest form (mutate declared intent, controllers
reconcile), avoids inventing a throwaway IPC layer, and is safe under SQLite WAL with
short transactions. The CLI's store access goes through the same `StateStore` port as the
daemon's, so swapping it to a REST client in v0.2 touches only the CLI wiring.
