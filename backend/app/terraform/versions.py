"""Tool versions the generated Terraform is written against.

AWS_PROVIDER_VERSION must equal ARG AWS_PROVIDER_VERSION in sandbox/Dockerfile:
the sandbox mirror holds exactly one provider version, so `terraform init`
fails offline if they differ. tests/unit/test_renderer.py enforces this.
"""

AWS_PROVIDER_VERSION = "6.74.0"
TERRAFORM_REQUIRED_VERSION = ">= 1.9.0, < 2.0.0"
