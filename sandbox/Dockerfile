# Sandbox image: terraform + checkov with the AWS provider baked in, so
# containers can run with --network none.
#
# UNTESTED starter. Task 3: confirm the current stable versions, build, and
# prove `terraform init -backend=false` works without network.
FROM python:3.12-slim

ARG TERRAFORM_VERSION=1.9.8
# Must match AWS_PROVIDER_VERSION in backend/app/terraform/versions.py
# (the generated versions.tf pins it; a unit test checks the two agree).
ARG AWS_PROVIDER_VERSION=6.74.0
ARG CHECKOV_VERSION=3.2.300

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl unzip ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# TODO(Task 3): verify the download against HashiCorp's published SHA256SUMS.
RUN curl -fsSLo /tmp/tf.zip \
      "https://releases.hashicorp.com/terraform/${TERRAFORM_VERSION}/terraform_${TERRAFORM_VERSION}_linux_amd64.zip" \
 && unzip /tmp/tf.zip terraform -d /usr/local/bin \
 && rm /tmp/tf.zip

RUN pip install --no-cache-dir "checkov==${CHECKOV_VERSION}"

# Build a filesystem mirror containing exactly one provider version.
# The generated versions.tf must pin the same version.
RUN mkdir -p /opt/mirror /tmp/seed \
 && printf 'terraform {\n  required_providers {\n    aws = {\n      source  = "hashicorp/aws"\n      version = "%s"\n    }\n  }\n}\n' "${AWS_PROVIDER_VERSION}" > /tmp/seed/versions.tf \
 && cd /tmp/seed \
 && terraform providers mirror /opt/mirror \
 && rm -rf /tmp/seed

# Tell terraform to install providers only from the mirror, never the network.
COPY terraformrc /etc/terraformrc
ENV TF_CLI_CONFIG_FILE=/etc/terraformrc \
    TF_IN_AUTOMATION=1 \
    CHECKPOINT_DISABLE=1

COPY runner.py /opt/runner.py

RUN useradd --uid 10001 --create-home sandbox \
 && mkdir /work && chown sandbox:sandbox /work
USER 10001
WORKDIR /work

ENTRYPOINT ["python", "/opt/runner.py"]
