# wspr-recorder documentation index

> **Audience:** all
> **Status:** current
> **Verified against:** wspr-recorder 240f329 on 2026-08-23 — code
> **Canonical for:** the map of this repo's docs

★ = canonical; when two docs disagree the ★ one wins. Suite-wide front door:
[HamSCI/sigmond docs](https://github.com/HamSCI/sigmond/blob/main/docs/README.md).

| Doc | Audience | What it gives you |
|-----|----------|-------------------|
| [../README.md](../README.md) | all | what this client is, quick start |
| [ARCHITECTURE.md](ARCHITECTURE.md) ★ | contributor | internals: the high-level pipeline |
| [CONFIG.md](CONFIG.md) ★ | operator/contributor | TOML config reference + environment variables |
| [CARRIER-ARCHIVE.md](CARRIER-ARCHIVE.md) | operator/contributor | optional (off by default) archive of spots' carriers (WW0WWV only in the beta) + its browser: WW0WWV vs WWV Doppler |
| [KIWISDR.md](KIWISDR.md) | operator/contributor | KiwiSDR sources: config, channels, band schedule, timing |
| [INSTALL.md](INSTALL.md) | contributor | standalone install: deps, systemd, paths, Pattern A |
| [OPERATIONS.md](OPERATIONS.md) ★ | operator/contributor | running it day-to-day: starting/stopping, logs, health, troubleshooting |
| [REQUIREMENTS.md](REQUIREMENTS.md) | contributor | formal requirements, reconciled to code |
| [SIGMOND-CONTRACT.md](SIGMOND-CONTRACT.md) ★ | contributor | conformance map to sigmond's CLIENT-CONTRACT |
| [superpowers/specs/2027-01-02-kiwi-band-schedule-design.md](superpowers/specs/2027-01-02-kiwi-band-schedule-design.md) | contributor | design: band schedules for KiwiSDR sources |
| [archive/](archive/README.md) | — | history |
