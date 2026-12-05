# AI engineering assessment pack

Read ASSESSMENT.md first. API_CONTRACT.md is the exact application interface; MODEL_PROTOCOL.md describes the model fixture and real-provider adapter. The kit infrastructure runs, but the application is intentionally yours to implement.

- 20-hour submission window after access preflight; expected core effort 8 to 10 hours, hard stop at 12 focused hours.
- Core 50 points plus optional depth 50 points. See the gate conditions in ASSESSMENT.md.
- Start PostgreSQL and the gateway: `docker compose up -d --build db kit`.
- Use model fixture mode for systems tests, actual-model mode for AI evidence.
- Do not modify kit code or labelled fixtures to make probes pass. You may add your own tests/data separately.
- Fixed kit credentials and fictional data are local assessment fixtures. No actual payment, messaging or account changes occur.
- Optional load checker measures acknowledgement latency only; record worker drain/completion separately.
