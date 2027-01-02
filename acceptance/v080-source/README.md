# Disabled source-only POSIX acceptance proposal

From prior run 50295945180/harness commit 8196295223783d58457e69e3aa81398d70d8c14a:
macOS ARM64 tested native source, Ubuntu ARM64 tested the older 1051 hosted
package. The x64 OCI job made that run red; this proposal has no OCI job.

The new two-host native source lanes check out exactly ce0676fb with separately
pinned actions and build its unchanged C-01 native code via Cargo --locked.
They run the prior disposable strict mock Core, TLS, one-use pairing, WSS,
setup-token/restore checks with the source version marker (not a stamped
package version), plus the new real owner POST positive, CSRF denial and
fresh browser owner-versus-missing equivalence. No external model, account,
host state, deployment, AVD, package cache or release prerequisites.
Synthetic credentials never appear in logs. No artifact upload or publication.
Record toolchain and resolved Python package versions; the macOS/ARM dependency
installation is not a separately sealed release wheel set.

This is not the final Linux release archive, cross-version migration/rollback,
a packaged client, live UI acceptance, production approval, or an arm64 native
runtime result before the hosted job really runs. No access to release
credentials or artifact download is required. An independently reviewed,
expressly authorized activation on a fresh exact validation branch is still
needed. The draft guard is hard false.
