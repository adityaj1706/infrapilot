# Cost image: the Infracost v0.10 CLI and nothing else.
#
# Unlike the sandbox it has outbound network (the pricing API) and receives
# one secret, INFRACOST_API_KEY, from the worker. It holds no shell, no
# package manager and no other tools: the binary is statically linked.
#
# Built natively for the machine's architecture: the pinned release ships
# linux_amd64 and linux_arm64 binaries, each checked against a pinned hash.

# Builder base: the sandbox's pinned python:3.12-slim index (multi-arch).
ARG BUILDER_IMAGE=python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
# Final base: distroless static, nonroot tag, pinned by index digest (resolved
# 2026-12-04; amd64 and arm64). It has CA certificates, /etc/passwd with the
# nonroot user (65532) and nothing else.
# Update: docker buildx imagetools inspect gcr.io/distroless/static-debian12:nonroot
ARG FINAL_IMAGE=gcr.io/distroless/static-debian12:nonroot@sha256:afa5c872c891853ca7fcf1f12c3edb23f7eeef36189728842dd51042ff57f7ab

# ---- builder ---------------------------------------------------------------
FROM ${BUILDER_IMAGE} AS builder

ARG INFRACOST_VERSION=v0.10.54
# SHA256 of infracost-linux-<arch>.tar.gz for INFRACOST_VERSION. Each matched
# both the release's .sha256 file and GitHub's asset digest on 2026-12-04.
ARG INFRACOST_SHA256_AMD64=5345f721ec2df7b1ab851a3417906542b2379d01e6fd0f532a4f6d5361be529b
ARG INFRACOST_SHA256_ARM64=4bb5decfb7a188549dedae3f2d4dc835925635aff49158b775ac0485f2d9d50c
# Set by BuildKit to the platform being built (amd64 or arm64).
ARG TARGETARCH

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# The download must match both the pinned hash and the release's .sha256;
# a mismatch with either, or an unsupported architecture, fails the build.
WORKDIR /tmp/ic
RUN case "${TARGETARCH}" in \
      amd64) sha="${INFRACOST_SHA256_AMD64}" ;; \
      arm64) sha="${INFRACOST_SHA256_ARM64}" ;; \
      *) echo "unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && tgz="infracost-linux-${TARGETARCH}.tar.gz" \
 && base="https://github.com/infracost/infracost/releases/download/${INFRACOST_VERSION}" \
 && curl -fsSLO "${base}/${tgz}" \
 && curl -fsSLO "${base}/${tgz}.sha256" \
 && sha256sum -c "${tgz}.sha256" \
 && echo "${sha}  ${tgz}" | sha256sum -c - \
 && tar -xzf "${tgz}" \
 && install -m 0755 "infracost-linux-${TARGETARCH}" /usr/local/bin/infracost \
 && mkdir -p /stage/work /stage/out /stage/home \
 && rm -rf /tmp/ic

# ---- final -----------------------------------------------------------------
FROM ${FINAL_IMAGE}

COPY --from=builder /usr/local/bin/infracost /usr/local/bin/infracost
# /work receives the .tf files, /out the JSON report; both owned by nonroot
# so the archive API copy and the CLI can write them.
COPY --from=builder --chown=65532:65532 /stage/work /work
COPY --from=builder --chown=65532:65532 /stage/out /out
COPY --from=builder --chown=65532:65532 /stage/home /home/nonroot

# Read from the v0.10.54 source (internal/config/config.go, cmd/infracost/main.go):
# SKIP_UPDATE_CHECK: no GitHub/Homebrew version lookup.
# ENABLE_CLOUD=false: no Infracost Cloud settings query and no upload of the
#   estimate. The pricing API still receives one usage event per run; v0.10
#   has no switch for it outside its own test mode.
# DISABLE_ENVFILE: never load a .env from the working directory (only .tf
#   files are copied in, so this is defence in depth).
ENV HOME=/home/nonroot \
    INFRACOST_SKIP_UPDATE_CHECK=true \
    INFRACOST_ENABLE_CLOUD=false \
    INFRACOST_DISABLE_ENVFILE=true \
    INFRACOST_NO_COLOR=true

USER 65532:65532
WORKDIR /work

# The only command this image runs. The worker never passes one.
ENTRYPOINT ["/usr/local/bin/infracost", "breakdown", "--path", "/work", "--format", "json", "--out-file", "/out/infracost.json"]
