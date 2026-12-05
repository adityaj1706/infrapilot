# 0006. Read-only sandbox; files over stdin/stdout

Status: Accepted (Task 18; invariants 5 and 6)

## Context
Terraform runs a provider binary and Checkov parses files written from input,
so they run in a container. That container must not reach the network, the host
filesystem or any secret, and must not fill a disk. Docker's archive API refuses
to copy into a read-only root, even into a tmpfs ("container rootfs is marked
read-only"), and it can't see tmpfs contents.

## Decision
- **Container settings:** `--network none`, user 10001, all capabilities dropped,
  `no-new-privileges`, a read-only root, and tmpfs mounts `/work` 32 MiB, `/tmp`
  32 MiB and `/dev/shm` 8 MiB (all noexec). Largest file 16 MiB, 1 CPU, 256 pids,
  1608 MiB memory, 120 s timeout.
- **Transfer:** the `.tf` files go in as a tar on the container's stdin. One JSON
  result comes out on stdout, with logs on stderr, over one Docker attach socket
  (`StreamPump`).
- **The image:** the AWS provider is baked in as a filesystem mirror, so `init`
  needs no network.

## Alternatives
- **Bind mounts.** Rejected: they expose a host path.
- **A writable root with the archive API.** That was the Task 3–17 design, and
  it has no disk quota.
- **gVisor or rootless Docker.** Stronger isolation, but more setup. Deferred
  (P2).

## Consequences
- **No host path is involved at all**, and a full tmpfs gives a clean
  `sandbox_disk_full` error. tmpfs pages count toward the memory limit, so the
  limit is the 1.5 GiB process budget plus every tmpfs.
- The worker needs the Docker socket, which is root-equivalent. Only the worker
  gets it, in compose too.
- The transfer relies on docker-py internals (`SocketIO._sock`), so the SDK is
  pinned `<8`.
- The cost container (ADR 0010) can't use this design yet.
