# Sandbox image: terraform + checkov with the AWS provider baked in, so
# containers can run with --network none.
#
# Two stages: the builder has curl/unzip and network access to fetch and
# verify terraform and the provider; the final image gets only the results.

# Base image pinned by digest (multi-arch index of python:3.12-slim, resolved
# 2026-11-27), so a re-pushed tag cannot change what we build on.
# Update: docker buildx imagetools inspect python:3.12-slim
ARG BASE_IMAGE=python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

# ---- builder ---------------------------------------------------------------
FROM ${BASE_IMAGE} AS builder

ARG TERRAFORM_VERSION=1.17.2
# SHA256 of terraform_${TERRAFORM_VERSION}_linux_amd64.zip, copied from
# HashiCorp's SHA256SUMS after checking that file's GPG signature against
# HashiCorp's key (fingerprint C874 011F 0AB4 0511 0D02 1055 3436 5D94 72D7 468F).
ARG TERRAFORM_SHA256=e6f16b2f0b137ee5729caa8c4e79a3bae4ee261acd198a1fcfa8584a6296605b
# Must match AWS_PROVIDER_VERSION in backend/app/terraform/versions.py
# (the generated versions.tf pins it; a unit test checks the two agree).
ARG AWS_PROVIDER_VERSION=6.74.0

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl unzip ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# The download must match both the pinned hash and HashiCorp's published
# SHA256SUMS; a mismatch with either fails the build.
WORKDIR /tmp/tf
RUN base="https://releases.hashicorp.com/terraform/${TERRAFORM_VERSION}" \
 && zip="terraform_${TERRAFORM_VERSION}_linux_amd64.zip" \
 && curl -fsSLO "${base}/${zip}" \
 && curl -fsSLO "${base}/terraform_${TERRAFORM_VERSION}_SHA256SUMS" \
 && grep " ${zip}\$" "terraform_${TERRAFORM_VERSION}_SHA256SUMS" | sha256sum -c - \
 && echo "${TERRAFORM_SHA256}  ${zip}" | sha256sum -c - \
 && unzip "${zip}" terraform -d /usr/local/bin \
 && rm -rf /tmp/tf

# Fetch exactly one provider version (terraform checks the registry's
# signed checksums), then convert the packed mirror (zips) into the unpacked
# layout. With an unpacked mirror, `terraform init` symlinks the provider
# into .terraform instead of extracting ~700 MB into /work on every run.
WORKDIR /tmp/seed
RUN printf 'terraform {\n  required_providers {\n    aws = {\n      source  = "hashicorp/aws"\n      version = "%s"\n    }\n  }\n}\n' "${AWS_PROVIDER_VERSION}" > versions.tf \
 && terraform providers mirror -platform=linux_amd64 /tmp/packed \
 && dest="/opt/mirror/registry.terraform.io/hashicorp/aws/${AWS_PROVIDER_VERSION}/linux_amd64" \
 && mkdir -p "${dest}" \
 && unzip -q "/tmp/packed/registry.terraform.io/hashicorp/aws/terraform-provider-aws_${AWS_PROVIDER_VERSION}_linux_amd64.zip" -d "${dest}" \
 && rm -rf /tmp/packed /tmp/seed

# ---- final -----------------------------------------------------------------
FROM ${BASE_IMAGE}

# Checkov and all of its dependencies, pinned with hashes (generated from
# requirements.in by `make lock-sandbox`). pip rejects any file whose hash
# differs, and --no-deps means nothing outside the lock is installed.
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

COPY --from=builder /usr/local/bin/terraform /usr/local/bin/terraform
COPY --from=builder /opt/mirror /opt/mirror

# Terraform installs providers only from the mirror, never the network.
# CHECKPOINT_DISABLE: no terraform version/alert check.
# CKV_SKIP_PACKAGE_UPDATE_CHECK: no checkov PyPI version check (read from
# checkov's source, common/util/env_vars_config.py; not in --help).
COPY terraformrc /etc/terraformrc
ENV TF_CLI_CONFIG_FILE=/etc/terraformrc \
    TF_IN_AUTOMATION=1 \
    CHECKPOINT_DISABLE=1 \
    CKV_SKIP_PACKAGE_UPDATE_CHECK=true

COPY runner.py /opt/runner.py

RUN useradd --uid 10001 --create-home sandbox \
 && mkdir /work && chown sandbox:sandbox /work
USER 10001
WORKDIR /work

ENTRYPOINT ["python", "/opt/runner.py"]
