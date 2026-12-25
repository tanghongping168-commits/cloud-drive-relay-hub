# Third-Party Source Notices

The original Pan-Relay license and copyright in LICENSE remain unchanged.
Dependencies retain their respective licenses. This file records adopted source,
not every project mentioned in design or research documents.

## ReadyKit Workspace Components

Source: https://github.com/level09/readykit
Commit: 5e52dbcbb51aedff3bfaf2e04131d86168a873ad
Original: enferno/services/workspace.py
Adapted in: src/services/tenant_service.py, src/services/agent_auth_service.py
Changes: sqlite3 persistence, independent agent authentication, caller-owned
transactions, atomic tenant/wallet/domain creation and request-digest checks.
Upstream isolation test scenarios inform tests/test_distribution_identity.py.

MIT License

Copyright (c) 2020 Nidal Alhariri

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## QR Code Generator for JavaScript

Source: https://github.com/kazuhikoarase/qrcode-generator
Release: js2.0.4, commit 83b7e8fe3fddd3b0368dbafd6ce56995bd25e3c8
Original: js/dist/qrcode.js
Local: static/vendor/qrcode-generator/qrcode.js (no logic changes)
Full license retained at static/vendor/qrcode-generator/LICENSE.
The word 'QR Code' is a registered trademark of DENSO WAVE INCORPORATED.

MIT License

Copyright (c) 2009 Kazuhiko Arase

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## NeoCore Pure Model Subset

Source: https://github.com/markinkus/neocore-ledger
Commit: 143e50b42b1cc0719826d9e66d4f0cbebdbea48c
Original files: neocore/money.py, neocore/ledger/models.py, neocore/exceptions.py
Local files: src/vendor/neocore_subset/money.py, ledger_models.py, exceptions.py
Changes: source headers and relative imports. The separate project points bridge
adds integer validation and PTS registration. The upstream engine, store, CLI and
database schema are not included. The original license is also preserved beside
the adopted source in src/vendor/neocore_subset/LICENSE.

MIT License

Copyright (c) 2026 NeoCore contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## Dnspython Runtime Dependency

Source: https://github.com/rthalley/dnspython
Version: 2.9.2, pinned in requirements.txt; no source vendored or modified here.
License text retained from dnspython-2.9.2.dist-info/licenses/LICENSE.

ISC License

Copyright (C) Dnspython Contributors

Permission to use, copy, modify, and/or distribute this software for
any purpose with or without fee is hereby granted, provided that the
above copyright notice and this permission notice appear in all
copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL
WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED
WARRANTIES OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE
AUTHOR BE LIABLE FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL
DAMAGES OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR
PROFITS, WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER
TORTIOUS ACTION, ARISING OUT OF OR IN CONNECTION WITH THE USE OR
PERFORMANCE OF THIS SOFTWARE.

Copyright (C) 2001-2017 Nominum, Inc.
Copyright (C) Google Inc.

Permission to use, copy, modify, and distribute this software and its
documentation for any purpose with or without fee is hereby granted,
provided that the above copyright notice and this permission notice
appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND NOMINUM DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL NOMINUM BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT
OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

## Font Awesome Free 6.4.2

Source: https://github.com/FortAwesome/Font-Awesome
Commit: f0c25837a3fe0e03783b939559e088abcbfb3c4b
Copyright 2023 Fonticons, Inc. (https://fontawesome.com)
The unchanged CSS and its eight WOFF2/TTF files are hosted locally in
static/vendor/fontawesome. Their original attribution comments and embedded
font metadata are retained. Full upstream licensing and attribution conditions
are preserved in static/vendor/fontawesome/LICENSE.txt: code MIT, fonts SIL
OFL 1.1, and the upstream icon attribution section CC BY 4.0. Brand trademarks
remain their owners' property. No SVG/JS icon collection is copied here.
File hashes and provenance are recorded in that directory's provenance.json.
The original project license and other notices are unchanged.

## braces 3.0.3 Build-Only Patch Contexts

Source: https://github.com/micromatch/braces/tree/3.0.3
Historical local patch contexts were used before the authorized Tailwind 4
migration. The patch and dependency have now been removed from the active build.
This notice remains for provenance and retained historical copies; the upstream
advisory was not edited or represented as an upstream fixed release.

The MIT License (MIT)

Copyright (c) 2014-present, Jon Schlinkert.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.

## Tailwind CSS 4.3.3 And Retained V3 Palette

Source: https://github.com/tailwindlabs/tailwindcss/tree/v4.3.3
Official Node compiler and Oxide scanner are build-only dependencies, locked by
npm integrity. The generated CSS retains its upstream MIT banner. Exact v3.4.17
palette values are retained in assets/tailwind-compat.css for existing themes.
Full upstream MIT notices are preserved in assets/licenses/tailwindcss-3.4.17-MIT.txt
and assets/licenses/tailwindcss-4.3.3-MIT.txt. Original project and other licenses
are unchanged. No Node compiler or watcher is added to the Python runtime.

## Quark QR Authentication Adaptation

Source: https://github.com/OP404OP/quarkdownloaderpro
Commit: 10ba69cc7c05c59982147049a811ac3777a83f3a
Selected source: src-tauri/src/quark_client.rs and frontend/src/features/auth/AuthModal.tsx.
The QR challenge, polling, ticket exchange and cookie-completion sequence is
adapted into src/clients/quark_qr_client.py. No downloader, React/Tauri runtime,
cookie-to-browser endpoint, proxy, credential store or browser installation is imported.
The original project license is unchanged. The upstream license is also retained
in src/vendor/quark_qr_protocol/LICENSE.

MIT License

Copyright (c) 2026 IsNull

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
## SQLite Native Runtime

SQLite 3.54.1, released 2026-10-16. Upstream dedicates the deliverable SQLite
library/source to the public domain: https://www.sqlite.org/copyright.html
Fixed official source, Windows x64 archive hashes and SQLITE_SOURCE_ID are in
deploy/sqlite-runtime.lock.json. Source is not edited. Linux release builds use
the official amalgamation; local/CI Windows clones use the official x64 DLL.
The preparation tool and compiler flags are local integration, not upstream code.
This does not remove or replace the Python distribution's licenses, the project
MIT license or any other third-party notices. CPython runtime clones retain their
original license files and exclude user site packages.

# Aliyunpan API Query Envelope Adaptation

Source: https://github.com/tickstep/aliyunpan-api
Commit: `84981629f078042e3d43b78964694eb6b55ce406`.
Copyright (c) 2020 tickstep.
License: Apache License, Version 2.0. Full text is retained at
`src/vendor/aliyunpan_protocol/LICENSE`.

The read-only asynchronous-task batch request envelope from
`aliyunpan_web/file_save.go` (`getAsyncTaskGetBatchRequestList`) is adapted into
`AliyunPanClient._wait_copy_tasks` in `src/clients/aliyun_client.py`.
Modified for the existing Python requests client: bounded rounds/time/batch size,
strict task identity, terminal state and item-count validation, no write retries,
and existing worker uncertainty handling. Upstream's HTTP-status-only completion
check is not adopted. No Go code, package, executable or authentication helper is
installed.
The read-only file-list and existing-share-list request structures from
`aliyunpan_web/file_directory.go` (`fileListReq`) and
`aliyunpan_web/file_share.go` (`GetShareLinkListReq`) are also adapted into
`src/services/remote_transfer_recovery_service.py` for native Aliyun recovery.
Local changes add fixed HTTPS routes, original-account/drive/file-set verification,
bounded marker pagination and response sizes, ambiguity/expiry rejection and reuse
of the existing fenced settlement transaction. No upstream retries, signature
session creation, response logging, file writes or unbounded collection are adopted.
Other inspected files remain protocol references only.
No upstream NOTICE file is present in the reviewed repository tree.

