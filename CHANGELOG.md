# Changelog

## [0.3.1](https://github.com/thalesgmartins/colab-manager/compare/v0.3.0...v0.3.1) (2026-12-19)


### Bug Fixes

* use Google OIDC v1 userinfo endpoint and allow Ollama cross-host origins ([377c12f](https://github.com/thalesgmartins/colab-manager/commit/377c12fa205958d47a2dd87c8f9bedbba56daf09))

## [0.3.0](https://github.com/thalesgmartins/colab-manager/compare/v0.2.1...v0.3.0) (2026-12-19)


### Features

* complete v0.3.0 hardening, modular refactor, contextual UX, history filters/CSV, and mypy/coverage CI ([561f3c0](https://github.com/thalesgmartins/colab-manager/commit/561f3c0be7b2e207fdb2f557753444b6e2c0beb5))

## [0.2.1](https://github.com/thalesgmartins/colab-manager/compare/v0.2.0...v0.2.1) (2026-12-18)


### Documentation

* improve quickstart, Google OAuth2 setup, and token troubleshooting ([5b96a5f](https://github.com/thalesgmartins/colab-manager/commit/5b96a5f57cbc6b2c4181e816d889c3afbc0e960c))

## [0.2.0](https://github.com/thalesgmartins/colab-manager/compare/v0.1.0...v0.2.0) (2026-12-18)


### Features

* decouple standalone colab-manager with dual-plane auth and core resilience ([9802643](https://github.com/thalesgmartins/colab-manager/commit/980264347572689ad34f705f9ae8db5329277eb2))

## 0.1.0 (2026-12-16)


### Features

* add interactive WebSocket PTY terminal (xterm.js) with SSH ControlMaster multiplexing ([ac0395c](https://github.com/thalesgmartins/colab-manager/commit/ac0395cb535dc24eed6530a0866f6b83fbac7780))
* initial Colab AI Manager web dashboard, YAML presets, Docker setup, and CLI scripts ([e19c31d](https://github.com/thalesgmartins/colab-manager/commit/e19c31d4af2ef092d6e86c23e82af415355fcf19))
* refactor dashboard with SSE live logs, tabbed UI, preset form CRUD, and upgraded terminal ([95dfb4f](https://github.com/thalesgmartins/colab-manager/commit/95dfb4f81cadebb790ad445ecff9de3d92a47b23))
* release v0.1.0 architecture, Midas API, tests, and CI/CD workflows ([4dc94a0](https://github.com/thalesgmartins/colab-manager/commit/4dc94a004d89957b00a682d877608d5567298baf))


### Bug Fixes

* pass -F /dev/null to ssh to ignore mounted ~/.ssh/config ownership in Docker ([e2d7f19](https://github.com/thalesgmartins/colab-manager/commit/e2d7f194479748b288cd21feab3a56f80b34d334))
