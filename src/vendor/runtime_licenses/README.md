# Runtime operating-system license records

These unmodified standard license texts are retained from the prior reviewed
runtime's common-licenses directory. `provenance.json` records their source and
SHA-256. They do not imply that Debian packages are present in the Alpine runtime.

The release also retains the original APK database stanzas, including copyright
license identifiers, package origins, upstream URLs, exact versions, file lists,
checksums and Alpine aports build commits. `/app/runtime-inventory.json` records
the packages owning the actual copied files. The corresponding source recipes
are in `https://gitlab.alpinelinux.org/alpine/aports/-/tree/<commit>/main/<origin>`
using each record's `c` and `o` fields; upstream source URLs are recorded in those
recipes. Preserve these records when redistributing the runtime. This collection
is not a substitute for the corresponding upstream source or copyright notices.

CPython's original LICENSE and wheel distribution licenses/notices remain in
`/usr/local`. This directory does not change their licenses or the project license.
