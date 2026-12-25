# Upstream Reuse Manifest

Status: S03 onboarding adaptations, the S05 pure-model subset and the QR library below are adopted.
S01/S02 payment SDKs and S07 UI sources are not integrated. S04 has a local
HTTP permission adapter, but the Caddy service has not been installed or deployed.
The user selected an aggregate payment provider (name pending); S01/S02 remain
direct-payment alternatives and are not being installed or wired into payments.
The implementation remains in progress; this is not a production-readiness claim.

## Xunlei Source Pagination Cross-Check (2026-10-28)

Repository: [hawchou1995/pan-tree-export](https://github.com/hawchou1995/pan-tree-export/tree/7f7159926049f426c1be3e38d5384a5a04fdbca5).
Commit: `7f7159926049f426c1be3e38d5384a5a04fdbca5`.
Actual [LICENSE](https://github.com/hawchou1995/pan-tree-export/blob/7f7159926049f426c1be3e38d5384a5a04fdbca5/LICENSE)
starts with MIT, Copyright (c) 2026 XAUTHUB / 知识君眼镜哥 (intumu.com),
and records upstream MIT and Apache-2.0 portions. GitHub reports NOASSERTION;
the license text was read rather than replacing that classification with a guess.

| Original file | SHA-256 | Treatment |
| --- | --- | --- |
| `pan-tree-export.user.js` | `096f0e411cc584a1c3e81534cc173315fc56e81c113bbfa30a598cd0810f3abc` | Lines697-729 root `/share` pagination/continuation-token protocol cross-check only; no source copied into the application |
| `LICENSE` | `5a764d3e655ef0b21e8c669ddf95b127016bccbefe27e2a347935b8fee1599a7` | Retained with research evidence; no removal or relicensing |

Local target: existing `src/clients/xunlei_client.py`, `_share_entries`.
Local limits, complete-before-write validation, large-result persistence and
reference budgets are project-specific changes. No userscript, SDK, UI, package
or upstream test was imported. The downloaded research artifacts are excluded
from production images by the existing `output/` build-context rule.
OpenList `6aeaf1dafd66fd1ac2b7ca7104b41a69e0070749` (AGPL-3.0) and
thunder_pan_agent `51da53f25cee5c7ce908b21eba7529b9a1baf1fb` (GPL-3.0)
were also read for protocol facts; no code was incorporated from either.
Pinned sources/licenses/hashes: `output/xunlei-native-20261028/upstream/`.
See `xunlei-source-and-result-review.md` for tests and limits. This does not
establish an official supported API, live account compatibility or native
post-crash task/share recovery, which remains incomplete.

## S03 ReadyKit

Repository: https://github.com/level09/readykit
Commit: `5e52dbcbb51aedff3bfaf2e04131d86168a873ad`.
License: MIT, preserved in `THIRD-PARTY-NOTICES.md`.

| Original File | SHA-256 of Upstream UTF-8 Source | Treatment |
| --- | --- | --- |
| `enferno/services/workspace.py` | `2bde28053e5307efc78108622cf6ce20dd128f1b2352db51e10ba9b51c916294` | Selected creation/authorization/session-clearing behavior adapted |
| `enferno/app.py` | `23325993cff13729e6a4cb697bd11f7bc278694cb8a833eede445263c55cbfb7` | Selected creation/authorization/session-clearing behavior adapted |
| `tests/test_workspace_isolation.py` | `ea26c59bbdc8f1ec48209c254080f6c0f524c41480ced0893b153417d1b27f79` | Isolation scenarios adapted |
| `LICENSE` | `ba0ecfed402b1c86095434759809f81b2df8e4729065680891d972828151646e` | Notice preserved |

Adaptation targets: `src/services/tenant_service.py`, `src/services/agent_auth_service.py` and `tests/test_distribution_identity.py`.
Differences: no SQLAlchemy/Flask-Security dependency; independent agent sessions;
identity-derived tenant scope; caller-owned sqlite3 transactions; atomic user,
shop, wallet and domain creation; keyed request digests; explicit slug conflict
handling. This is an adapted implementation, not a verbatim full template import.

## S05 NeoCore

Repository: https://github.com/markinkus/neocore-ledger
Commit: `143e50b42b1cc0719826d9e66d4f0cbebdbea48c`.
License: MIT, preserved beside the source and in `THIRD-PARTY-NOTICES.md`.

| Original File | SHA-256 of Upstream UTF-8 Source | Target |
| --- | --- | --- |
| `neocore/money.py` | `68a3a68977485eaf1560eab005a0ebc8cc5177c25920b89ecedae01b82e872a2` | `src/vendor/neocore_subset/money.py` |
| `neocore/ledger/models.py` | `b678a6df94b3a636035350c434c7a5fedb8605ca296cfed07789bffeba7a77da` | `src/vendor/neocore_subset/ledger_models.py` |
| `neocore/exceptions.py` | `481ef7bd6b1578e8cde63cbc2c18a8bc78ce0eea3c5b317bee57eb98addf62c9` | `src/vendor/neocore_subset/exceptions.py` |
| `LICENSE` | `7eac2ed2dfdf2895618b00e22a64d2caab672f6a863097d8456485b1298d45aa` | `src/vendor/neocore_subset/LICENSE` |

Local source changes: provenance comments and relative imports only.
`src/models/point_posting.py` is the separate L01-L03 adaptation layer: fixed PTS
registration, strict bounded integers, nonempty entries and signed-delta mapping.
`src/db/wallets.py` owns SQLite posting, business idempotency, reservations,
settlement, release, reversal, price snapshots and reconciliation locks.
The upstream engine, store, CLI, templates and schema are not imported.
No `neocore` package was installed.

U17 review (2026-10-22): the points bridge previously imported the legacy DB
package only for its error type, which also loaded dotenv/configuration.
`src/utils/distribution_errors.py` now owns the identical shared exception;
`src/db/distribution.py` re-exports it for existing callers. The adopted upstream
model files are unchanged. Four fresh-process stdlib-only tests exercise import,
construction, validation and side-effect guards; see point-model-isolation.md.
PTS registration is an intentional in-memory initialization, not a second store.
Target Linux/image verification remains separate and incomplete.

## Local QR Generator

Repository: https://github.com/kazuhikoarase/qrcode-generator
Release: `js2.0.4`, commit `83b7e8fe3fddd3b0368dbafd6ce56995bd25e3c8`.
License: MIT, retained in `static/vendor/qrcode-generator/LICENSE` and the notices.
Source: `js/dist/qrcode.js`, copied without logic changes; LF endings and one final newline.
Local SHA-256: `79ec86f82856005b1c887905cfccfcfbec3821ca61c7fd5a952faa5f778f791c`.
License SHA-256: `3a850fa5f08101db6f40676c2786e10bd2cd5fff7b12ffdf1e0c434d4e49d90c`.
Target: `static/vendor/qrcode-generator/qrcode.js`.
The shared storefront component generates bitmap QR images locally. No delivery
URL is sent to a third-party QR endpoint. No npm runtime dependency was added.
The three original MAIN search themes now use the same vendored library through
`static/js/local_qr.js` and `templates/_local_qr.html`, replacing their old remote
QR endpoints/CDN dependency. UTF-8 byte encoding, four-module quiet zones and
bounded inputs are applied locally; library failure leaves copy/open available.

## Existing Font Awesome Local Hosting

Repository: https://github.com/FortAwesome/Font-Awesome
Release: `6.4.2`, commit `f0c25837a3fe0e03783b939559e088abcbfb3c4b`.
This is the same release previously referenced by four templates, not a new
icon framework or dependency upgrade. Original `css/all.min.css`, all eight
referenced WOFF2/TTF files and `LICENSE.txt` are copied byte-for-byte into
`static/vendor/fontawesome/`. Per-file SHA-256 values are in `provenance.json`
and verified by `tests/test_local_static_assets.py` without network access.
CSS attribution and font metadata are intact. Keep the full upstream license:
CSS code MIT, fonts SIL OFL 1.1; the upstream license also describes CC BY 4.0
icon and brand-trademark conditions. No font subsetting, renaming or SVG/JS icon
collection was introduced. Runtime no longer depends on cdnjs for these icons.

## DNS And TLS Infrastructure

The legacy anonymous link checker also reuses the installed Requests adapter and
redirect stack, urllib3 connection pools/TLS, and dnspython bounded resolver.
`src/services/link_checker/transport.py` is a local boundary/pinned-address
extension, not a copied HTTP engine or a new runtime dependency. No third-party
source or license was removed. Scope and test limitations are documented in
`docs/link-checker-security-review.md`.

Domain policy/DNS/TLS and this transport share a small local numeric public-
unicast boundary (`src/utils/network_utils.py`) built on Python's standard
`ipaddress` parser/classification. It is not a copied IP parser, IANA registry
implementation or network library; there is no new dependency/license change.
The conservative multicast, mapped/transition, scope, site-local and deprecated
relay exclusions and per-address domain lease fences are local hardening,
not guarantees from Python/dnspython. See `distribution-domain-operations.md`.

`dnspython==2.8.0` is a normal Python dependency, not vendored source. It parses
TXT/A/AAAA with bounded resolver queries in `domain_lifecycle_service.py`.
Its ISC license is included in the installed distribution's license metadata;
keep that metadata when distributing dependencies. No DNS protocol was rewritten.
Reference: https://dnspython.readthedocs.io/en/stable/resolver-class.html.

S04 Caddy remains an external service. The Flask loopback permission endpoint
implements the HTTP query/status contract, not Caddy's certificate engine.
Reviewed source: `modules/caddytls/ondemand.go` at the S04 research commit
`719db53e946181dd10a9aae36721c3251f7f8dc1` (Apache-2.0). No Caddy source or binary
is copied into this repository. Its old JSON `ask` field is deprecated there;
pin the actual release/build/digest and validate its HTTP permission settings
before deployment. Production DNS, CA issuance and renewal are not yet accepted.

The new domain, notification and distribution admin pages use this repository's
Flask/vanilla-JS conventions. They are not a copied Nexior/S07 implementation.
Existing local UI libraries and their notices must remain intact.

The history/report, runtime policy/capacity and manual recovery modules extend
these existing Flask/sqlite3 transaction, queue and ledger services. They add no
third-party engine, copied dashboard source, payment SDK or new icon dependency.
Existing upstream notices and the original project license are unchanged.

The separate release launcher/manifest reuses the existing worker entrypoints,
python-dotenv parser, Waitress proxy/stop behavior and Docker Compose's file
secret/profile/bind mechanisms. It does not copy an upstream orchestrator or
introduce a new HTTP server, YAML library, payment SDK or runtime dependency.
Waitress/dotenv licenses remain in installed package metadata; preserve that
metadata with dependencies. Original repository and vendored source notices are
copied into the release image. Real Linux build/run is still unverified; see
`docs/distribution-production-orchestration.md`.

Dependency security updates keep the existing Flask/PyJWT/Requests/dotenv stack.
Application, bootstrap and isolated audit/generation tools have separate hashed
locks. `pip-audit==2.10.1` (Apache-2.0) and `uv==0.13.4` (MIT OR Apache-2.0)
are installed as tools only; no source is vendored and they are not added to the
application image. Preserve installed distribution license metadata for all
runtime packages. Local regression fixtures are synthetic, not copied upstream
test suites. The former npm build-only advisory chain has been removed by the
authorized Tailwind 4 upgrade; see `docs/tailwind4-upgrade.md`. No claim of full OS/native/asset audit
or byte-for-byte image reproduction is implied by the locks or advisory scan.

### Historical Tailwind 3 Parser Mitigation

The former Tailwind 3.4.17 build overrode its selector parser dependency
with the official `postcss-selector-parser` 7.1.6 package (MIT), tag commit
`4eb3468e754f9f94d2092d103767bae98aa41438`. npm integrity is pinned in the
lockfile and the package's MIT notice is retained unchanged. This crosses the
parent dependency's declared major range and is supported by project-specific
API comparisons and byte-identical CSS builds, not an upstream compatibility
promise. PostCSS 8.5.30 was already installed; it is now an explicit dev input
for the local AST validation gate, not a new runtime package or copied parser.
That build delegated to the Tailwind 3 CLI and standard Node APIs. Its original
raw braces advisory and later risk decisions remain historical evidence, not a
current exception. Tailwind 4 now has no CLI/watch dependency; selector-parser
is a direct test dependency rather than a cross-major override. See the current
Tailwind 4 section below and the upgrade guide.

Public registration/search admission also reuses these local sqlite3 transaction,
admin receipt and policy conventions. It adds no third-party CAPTCHA, hosted
rate-limit service, billing engine or dependency. The bounded UTC and fixed
five-minute budgets are local code, not an adopted claim of DDoS protection.

## Quark QR Authentication

Repository: https://github.com/OP404OP/quarkdownloaderpro
Commit: `10ba69cc7c05c59982147049a811ac3777a83f3a`.
License: MIT, retained in `src/vendor/quark_qr_protocol/LICENSE` and notices.

| Original File | SHA-256 of Upstream Source | Treatment |
| --- | --- | --- |
| `src-tauri/src/quark_client.rs` | `866306f944167906ba755dcc7ac8a471edfd0d52444837f92c4259f0c350ab94` | QR token/query/ticket and cookie-completion sequence adapted to Python |
| `frontend/src/features/auth/AuthModal.tsx` | `c1a01cc7ba986ff40a00eed71f440ad0b1e851a2f83b9957238b95a3dfcd6539` | QR URL parameters and 120-second local window adapted, not React source copied |
| `LICENSE` | `f29b47d3ca1463181f539b154aace9da9bd1116353c09859944cf601b355a91e` | Copyright and permission preserved |

Targets: `src/clients/quark_qr_client.py`, `src/services/agent_qr_service.py`,
`static/js/agent_qr.js`, agent routes and the v9 explicit auth-session migration.
Local differences: fixed official HTTPS endpoints, no credential relay, redirects
disabled, bounded private requests, strict cookie/identity/drive validation,
session-derived ownership, encrypted transient state, leased non-overlapping
polls, explicit final binding, atomic account creation and cancellation fencing.
Final cookies are captured and validated after identity/quota verification,
including provider cookie rotation. Browser recovery storage is optional for
the current page, and unknown polls may be safely cancelled through the same
server fence. These are local hardening changes, not upstream guarantees.
Cookies never return to the browser. Local QR rendering reuses the existing MIT
qrcode-generator. No Tauri, React, browser runtime or new package was installed.

Other inspected candidates: `ihmily/QuarkPanTool` (Apache-2.0, browser-based
automation, not adopted); `Cp0204/quark-auto-save` and OpenList (AGPL-3.0,
not copied); `imeiming/quark-drive` (no repository license identified, not copied).
`muyan556/gopeed-extension-quark` is acknowledged by quarkdownloaderpro and was
inspected, but no source from it was copied for this QR module.

## braces Build-Only Local Depth Patch (Retired)

Official source: https://github.com/micromatch/braces/tree/3.0.3
Package: https://registry.npmjs.org/braces/-/braces-3.0.3.tgz
Integrity: `sha512-yQbXgO/OSZVD2IsiLlro+7Hf6Q18EJrKSEsdoMzKePKXct3gvD8oLcOQdIzGupr5Fj+EDe8gO/lxc1BzfMpxvA==`.

This is historical provenance; the patch script and braces dependency were
removed by the authorized Tailwind 4 migration. No active audit exception remains.
The official archive was downloaded without scripts and checked against the
then-current package-lock integrity. The retired `scripts/braces_patch.cjs` stored
exact original source hashes and minimal replacement contexts for parse, compile,
expand, stringify and utils. It applied local fixed depth guards at explicit
build/test time, preserving ordinary parsing and all upstream metadata. It is
not an upstream release, an alternative package version or an audit suppression.
The installed MIT license remains unchanged; its full notice is also retained
in THIRD-PARTY-NOTICES.md for the patch contexts. Runtime images do not gain Node.
The unsolicited weekly check was deleted; subsequent upstream review is manual.

## Tailwind 4 Official Build API

Source: https://github.com/tailwindlabs/tailwindcss/tree/v4.3.3
Packages tailwindcss, @tailwindcss/node and @tailwindcss/oxide are pinned to 4.3.3.
Use the public compile/optimize and Scanner APIs, without copying their engine
implementation or installing the CLI/watch graph. npm integrity pins the full
dependency closure. The old v3 palette is retained as CSS theme constants;
the original v3 and current v4 MIT notices are kept in assets/licenses.
Local differences: fixed input/import/source policy, isolated bounded compiler,
AST cascade-layer flattening for existing unlayered CSS, separate public/admin
preflight behavior, legacy utilities and mobile drawer translate compatibility.
This is not an upstream braces fix; the vulnerable dependency is absent.

## Evidence and Remaining Work

Completion hardening (2026-10-24): existing mobile/Xunlei adapters reject partial
or explicitly failed tasks, malformed completion envelopes and incomplete target
batches. Valid partial Xunlei IDs keep the v14 receipt path; malformed trace data
cannot upgrade fallback candidates into provider-response proof. No new upstream
source, tests, package or license was copied. Protocol compatibility limits,
actual temporary-ledger regression evidence and remaining live validation are in
`remaining-cloud-completion-review.md`. Existing other-client/orphan work is kept.

Remote query/recovery (2026-10-22): schema v13 reuses existing Quark/UC official
account/task/inventory/share-password endpoints, authenticated account Sessions,
credential leases and the original registry/point posting. The bounded streaming
query transport, persistent retry/lease table, fences and MAIN status projection
are local code, with no additional upstream source, SDK, dependency or scheduler.
Queries never create shares, store copies or delete files. Public protocol records
are cross-checks, not provider guarantees. Other platforms, unknown-ID windows,
full orphan handling and real integration remain incomplete; see
`distribution-remote-recovery-operations.md`.

Transfer checkpoints (2026-10-22): schema v12 adds an immutable bounded receipt
table and reuses existing Quark/UC store, worker lease, ownership checks and MAIN
recovery details. The callback is local code; no additional upstream code, SDK,
service or dependency was introduced. It records primary save/share milestones,
not raw responses or credentials, and cannot authorize deletion or settlement.
Automatic querying was not part of that v12 milestone; the subsequent v13
two-provider subset is documented above. Other clients and full orphan recovery remain unfinished.
See `distribution-transfer-checkpoint-operations.md` for migration and evidence.

Cloud task hardening (2026-10-22): the existing Quark/UC GET task loops now
require their established integer completion state, rather than treating a
partial file/share ID as success before checking failure. This is a local
patch to existing adapters, with synthetic transport and actual disposable
delivery/accounting tests; no additional upstream source or test was copied.
Public comparison sources, protocol caveats, regression evidence and the
still-missing automatic remote-query requirement are recorded separately in
`docs/cloud-task-completion-review.md`. It does not extend the QR adoption scope
or license obligations, or prove live cloud compatibility.

Native runtime addition (2026-10-22): official SQLite 3.54.1 deliverable code is
public domain, unmodified. `deploy/sqlite-runtime.lock.json` pins the official
amalgamation archive, its independent sqlite3.c SHA3, Windows x64 DLL archive,
sizes and full source identity. `scripts/prepare_sqlite_runtime.py` adds only
bounded/hash-verified retrieval, explicit new-directory preparation and runtime
probes. Linux compile options and Windows clone receipts are retained separately.
No APSW/pysqlite replacement, sqlite3 monkey patch, automatic import-time loader
or application schema change is introduced. See sqlite-native-operations.md for
actual supported-environment proof and remaining target Linux/CI acceptance.

- Identity/migration gate: 41 isolated tests and desktop/mobile Playwright flow.
- Wallet tests, including review regressions and real spawned-process contention,
  are in `tests/test_distribution_wallets.py`; run results are recorded separately.
- Source adoption does not mean external payments, cloud sharing, custom-domain
  TLS or the complete distribution product is finished.
- Upstream version changes require a source/license diff and A/R/U regression.

# Aliyunpan Read-Only Async Query Adaptation (2026-10-26)

Repository: https://github.com/tickstep/aliyunpan-api
Commit: `84981629f078042e3d43b78964694eb6b55ce406`; Apache-2.0.
Copyright (c) 2020 tickstep; full license retained in
`src/vendor/aliyunpan_protocol/LICENSE`, notice in `THIRD-PARTY-NOTICES.md`.
The complete reviewed tree has no upstream NOTICE file.

Adapted source: `aliyunpan_web/file_save.go`, only the read-only
`getAsyncTaskGetBatchRequestList` envelope (id/method/url/body/headers).
Local target: `src/clients/aliyun_client.py`, `_wait_copy_tasks`.
The existing v4 batch endpoint remains; local validation requires all actual task
states to succeed and checks identities/errors/counts. Upstream's status-200-only
completion rule, unbounded list collection, token/signature code, writes and Go
dependencies are not adopted. This is not a full SDK import or official API guarantee.

The inspected share list implementation demonstrates v3 personal-drive pagination;
Alibaba PDS v2 list documentation is deprecated and is not proof that a personal-drive
recovery endpoint is currently supported. Full post-crash recovery remains incomplete.
GPL-3.0 aligo was researched but no source was incorporated.
Fixed source files and hashes are preserved in
`output/aliyun-recovery-20261026/upstream/source-receipt-final.json`.

2026-10-27 native recovery increment: the same pinned Apache-2.0 sources
`aliyunpan_web/file_directory.go:fileListReq` and
`aliyunpan_web/file_share.go:GetShareLinkListReq` supply read-only request shapes
to `remote_transfer_recovery_service._probe_aliyun`. Existing `copy_task_states`
validation is shared with the normal adapter rather than copying the success rule.
Original drive/parent, immutable copy mappings and exact share file sets replace
name/time guesses; marker loops/limits, ambiguous/expired shares and late object
changes stop posting. Existing leases, accounting and the default-off worker are
reused. The earlier statement that all share code was reference-only is historical;
the structures listed here are now adapted and their notices remain in the release.
No new SDK, dependency, task scheduler or live-provider approval is implied.

