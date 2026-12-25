# readsbstats documentation

New here? Start with the [project README](../README.md) — what readsbstats is,
screenshots, and installation. This folder holds the in-depth guides, grouped by
what you're trying to do.

## Reference — look something up

| Guide | Contents |
|---|---|
| [Configuration](configuration.md) | Every `RSBS_*` environment variable (defaults and limits), logging, airspace data, VDL2, database crash safety |
| [API Reference](api.md) | All HTTP API endpoints, SPA routes, and the SQLite database schema |

## How-to — get a task done

| Guide | Contents |
|---|---|
| [Operations](operations.md) | Updating code, the aircraft/airline DB, backups, retention sizing, VDL2/ACARS ingest (dumpvdl2 first), deployment security, crash recovery |
| [Troubleshooting](troubleshooting.md) | No data, a stuck collector, a blank page or map |
| [Integrations](integrations.md) | Telegram bot setup + commands, ghost-position and ground-speed filtering |
| [MCP server](mcp.md) | Optional LLM access: enabling `readsbstats-mcp`, client tokens, connecting a client, the 19 tools, limits |
| [Development](development.md) | Local setup, running the collector, tests, building the SPA, deploying to the Pi, making a release |
| [dumpvdl2 on an Airspy Mini](dumpvdl2-airspy-mini.md) | Driving dumpvdl2, the recommended VDL2 decoder (ATN CPDLC/ADS-C/MIAM), from an Airspy Mini via external IQ resampling |

## Explanation — understand the why

- [Architecture Decision Records](decisions/README.md) — the rationale behind key technical choices (24 ADRs).

## See also

[Contributing](../CONTRIBUTING.md) · [Security policy](../SECURITY.md) · [Changelog](../CHANGELOG.md) · [Third-party notices](../THIRD_PARTY_NOTICES.md)

---

Guides are organised along [Diátaxis](https://diataxis.fr/) lines — *reference*
(look it up), *how-to* (do a task), *explanation* (understand why).
