# Session data format

Phase 00 and simulation write `session_manifest.json`,
`resolved_config.json`, `provenance.json`, `events.csv`, `plan.json`,
`preflight_report.json`, `cache_manifest.json`, `display_results.jsonl`,
`display_results.json`, `resource_summary.json`, and `final_status.json` as the
session progresses. `display_results.jsonl` is the append-only per-result
stream; `display_results.json` is only its bounded count/frames summary.
The manifest includes the protocol seed and source commit used for
reproducibility. Sessions with configured fake cameras also write a bounded
`camera_manifest.json`.

Simulation plans include stable event IDs, frame offsets, phase, trial and
sequence IDs, photodiode intent, and protocol metadata. Camera recordings are
in `camera/<id>/` of the session. [Sessions that deliver water](behavior_sessions.md) add
CSV and JSON files with the names and columns of the older rigs.

`clock_status.json` says whether the UTC times of the session can be compared with an IRIG
recording; see [timing](timing.md#clock-check).

Reward plans distinguish `reward_scheduled` from `reward_delivered`; planned
events use `null` for the latter until a runtime observation exists. Eligible
roles carry frozen-source trajectory metadata and ten-block software plans use
an exact 90/10 schedule per eligible role. A session is not complete unless
its final status explicitly records the terminal lifecycle and any degraded or
cleanup errors.

When hardware reward delivery is enabled, the event log records one
`reward_command`, one `reward_valve_on`, one `reward_valve_off`, and one
`reward_complete` for each behavioral reward. Each event carries the semantic
role, configured BCM identity, requested continuous-open duration, monotonic
timestamp, and command/session/trial identity; off/complete events also carry
the measured software ON interval. Raw GPIO transitions are not represented as
a six-pulse behavioral reward.

In legacy operator-button configurations, an operator bait press is logged as
`manual_bait_request` before the same reward event sequence. Its input
identity and request timestamp remain separate from GPIO19 delivery events.
The current Pi 5 rig leaves GPIO23/24 unassigned; its audio path uses a USB adapter.
