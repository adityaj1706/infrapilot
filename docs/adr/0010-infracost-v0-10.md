# 0010. Infracost v0.10 CLI in its own container

Status: Accepted (Task 15)

## Context
Cost must be a real estimate or clearly "unavailable", never an invented
number. Infracost prices HCL without cloud credentials, but it needs an API key
and network access to its pricing API. The v2 CLI accepted only a browser login
in our tests and downloads plugins at run time.

## Decision
- **The image:** the v0.10.54 release binary, checked against a pinned SHA-256,
  on distroless static (user `nonroot`, native amd64 and arm64).
- **The container:** a separate cost container with outbound network,
  `INFRACOST_API_KEY` as its only variable, 256 MiB, 60 s and no capabilities.
- **Failures:** any failure records `{source: "unavailable", reason}`, and the
  run still reaches READY.
- **Caching:** an estimate is cached for 24 h by `files_hash` and CLI version.

## Alternatives
- **The v2 CLI.** Rejected for now: no non-interactive auth, and plugins
  downloaded at run time.
- **Running Infracost in the sandbox.** Rejected: the sandbox has no network by
  design.
- **Price lookups of our own.** Rejected: invented numbers.

## Consequences
- The sandbox stays offline, and only this container holds the one key it needs.
- **Known gap:** its root filesystem is writable. Nothing inside a distroless
  image can unpack stdin, and the archive API can't write into a read-only root.
  Closing this needs a pinned helper binary.
- v0.10.54 always sends one usage event (counts, no contents), and it can't be
  turned off outside its test mode.
- A future v2 migration is noted in the README.
