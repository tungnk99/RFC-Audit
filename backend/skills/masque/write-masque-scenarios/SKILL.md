---
name: write-masque-scenarios
description: How to build and debug a MASQUE (CONNECT-UDP / HTTP Datagrams / Capsules, RFC 9297 and RFC 9298) test scenario in the rfcv scenario DSL — establishing an HTTP/3 or HTTP/2 tunnel, negotiating Capsule-Protocol and H3_DATAGRAM settings, sending malformed capsules or invalid target ports, and reading the probe result. Use for every SELECT_TESTS task on a MASQUE requirement.
metadata:
  rfcv-task-types: SELECT_TESTS
  version: "1"
---

# Write and debug a MASQUE scenario

## Build

1. Call `tester__inspect_dsl` or `tester__list_examples` to see the exact operations, headers, capsule types, and finite values supported by the MASQUE backend.
2. Start from `tester__synthesize_draft` or the closest template in `adapters/masque/templates/` (e.g. `capsule_protocol_false`, `invalid_port`, `truncated_capsule`, `unknown_capsule`, `unknown_context_id`).
3. Ensure the precondition matches `rbs.state`:
   - For HTTP header / `:authority` / `Capsule-Protocol` / `SETTINGS_H3_DATAGRAM` checks: `connect` then send the CONNECT-UDP request or SETTINGS frame with the mutated field bound to `"$<field>"`.
   - For capsule framing (`DATAGRAM` capsule, truncated capsule, unknown capsule type, unknown Context ID): establish the CONNECT-UDP stream first, then send the capsule carrying `"$<field>"`.
4. Validate statically with `tester__validate_scenario`, then probe both a valid control variant and one violating variant via `tester__run_scenario`.
