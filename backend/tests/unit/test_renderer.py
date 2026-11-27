import os
import re
from pathlib import Path

import pytest
from jinja2 import UndefinedError

from app.spec.models import InfraSpec
from app.terraform import renderer
from app.terraform.renderer import (
    BUCKET_PREFIX_MAX,
    DB_IDENTIFIER_MAX,
    bucket_prefix,
    db_identifier,
    render,
)
from app.terraform.versions import AWS_PROVIDER_VERSION

FIXTURES = Path(__file__).parent.parent / "fixtures"
SPECS = sorted((FIXTURES / "specs").glob("*.json"))
DOCKERFILE = Path(__file__).resolve().parents[3] / "sandbox" / "Dockerfile"


def load(path: Path) -> InfraSpec:
    return InfraSpec.model_validate_json(path.read_text())


def spec_with_buckets(*buckets: dict) -> InfraSpec:
    return InfraSpec.model_validate(
        {"name": "demo", "network": {"nat_gateway": "none"}, "buckets": list(buckets)}
    )


def spec_with_db(*databases: dict, name: str = "demo", buckets: list | None = None) -> InfraSpec:
    return InfraSpec.model_validate(
        {
            "name": name,
            "environment": "staging",
            "network": {"nat_gateway": "none"},
            "databases": list(databases),
            "buckets": buckets or [],
        }
    )


def resource_block(hcl: str, rtype: str, name: str) -> str | None:
    match = re.search(rf'^resource "{rtype}" "{name}" \{{\n(.*?)^\}}', hcl, re.M | re.S)
    return match.group(1) if match else None


def test_fixture_specs_exist():
    assert [p.stem for p in SPECS] == ["base-network", "shop-data", "site-assets"]


@pytest.mark.parametrize("spec_path", SPECS, ids=lambda p: p.stem)
def test_golden_files(spec_path):
    golden_dir = FIXTURES / "golden" / spec_path.stem
    files = render(load(spec_path))
    if os.environ.get("UPDATE_GOLDEN") == "1":
        golden_dir.mkdir(parents=True, exist_ok=True)
        for old in golden_dir.glob("*.tf"):
            old.unlink()
        for name, content in files.items():
            (golden_dir / name).write_text(content)
    expected = {p.name: p.read_text() for p in golden_dir.glob("*.tf")}
    assert sorted(files) == sorted(expected)
    for name, content in files.items():
        assert content == expected[name], f"{spec_path.stem}/{name} differs from golden"


@pytest.mark.parametrize("spec_path", SPECS, ids=lambda p: p.stem)
def test_rendering_is_byte_identical(spec_path):
    spec = load(spec_path)
    first = render(spec)
    # Second render from an independently rebuilt spec, not the same object.
    second = render(InfraSpec.model_validate_json(spec.model_dump_json()))
    assert list(first) == list(second)
    assert {k: v.encode() for k, v in first.items()} == {k: v.encode() for k, v in second.items()}


def test_file_names_come_from_fixed_set_and_components_only_when_present():
    without = render(spec_with_buckets())
    assert list(without) == ["versions.tf", "providers.tf", "network.tf", "outputs.tf"]
    with_bucket = render(spec_with_buckets({"name": "data"}))
    assert list(with_bucket) == ["versions.tf", "providers.tf", "network.tf", "storage.tf", "outputs.tf"]
    both = render(spec_with_db({"name": "main"}, buckets=[{"name": "data"}]))
    assert list(both) == list(renderer.OUTPUT_FILES)


def test_public_access_block_matches_public_read():
    files = render(spec_with_buckets({"name": "priv"}, {"name": "pub", "public_read": True}))
    storage = files["storage.tf"]

    priv = resource_block(storage, "aws_s3_bucket_public_access_block", "priv")
    pub = resource_block(storage, "aws_s3_bucket_public_access_block", "pub")
    for flag in ("block_public_acls", "ignore_public_acls", "block_public_policy", "restrict_public_buckets"):
        assert re.search(rf"{flag}\s+= true", priv), flag
    for flag in ("block_public_acls", "ignore_public_acls"):
        assert re.search(rf"{flag}\s+= true", pub), flag
    for flag in ("block_public_policy", "restrict_public_buckets"):
        assert re.search(rf"{flag}\s+= false", pub), flag

    assert resource_block(storage, "aws_s3_bucket_policy", "priv") is None
    policy = resource_block(storage, "aws_s3_bucket_policy", "pub")
    assert policy is not None and "s3:GetObject" in policy


@pytest.mark.parametrize(
    ("field", "rtype"),
    [
        ("encryption", "aws_s3_bucket_server_side_encryption_configuration"),
        ("versioning", "aws_s3_bucket_versioning"),
    ],
)
def test_encryption_and_versioning_follow_spec(field, rtype):
    storage = render(spec_with_buckets({"name": "on"}, {"name": "off", field: False}))["storage.tf"]
    assert resource_block(storage, rtype, "on") is not None
    assert resource_block(storage, rtype, "off") is None


def test_nat_gateway_only_when_single():
    single = InfraSpec.model_validate({"name": "demo", "network": {"nat_gateway": "single"}})
    none = InfraSpec.model_validate({"name": "demo", "network": {"nat_gateway": "none"}})
    assert 'resource "aws_nat_gateway"' in render(single)["network.tf"]
    assert 'resource "aws_nat_gateway"' not in render(none)["network.tf"]
    assert 'resource "aws_eip"' not in render(none)["network.tf"]


def test_bucket_prefix_short_names_are_readable():
    assert bucket_prefix("shop", "dev", "uploads") == "shop-dev-uploads-"


def test_bucket_prefix_long_names_fit_and_stay_distinct():
    project = "p" + "a" * 30  # 31 chars, the NAME_PATTERN maximum
    a = bucket_prefix(project, "staging", "b" + "x" * 30)
    b = bucket_prefix(project, "staging", "b" + "x" * 29 + "y")
    for prefix in (a, b):
        assert len(prefix) <= BUCKET_PREFIX_MAX
        assert prefix.endswith("-") and "--" not in prefix
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]*", prefix)
    assert a != b


def test_service_template_not_implemented():
    spec = InfraSpec.model_validate({"name": "demo", "services": [{"name": "api"}]})
    with pytest.raises(NotImplementedError):
        render(spec)


def test_environment_fails_on_undefined_variable():
    with pytest.raises(UndefinedError):
        renderer._env.from_string("{{ missing }}").render()


def test_default_tags_and_region():
    spec = InfraSpec.model_validate({"name": "demo", "region": "ap-south-1", "environment": "staging"})
    providers = render(spec)["providers.tf"]
    assert 'region = "ap-south-1"' in providers
    assert re.search(r'Project\s+= "demo"', providers)
    assert re.search(r'Environment\s+= "staging"', providers)
    assert re.search(r'ManagedBy\s+= "infrapilot"', providers)


def test_provider_version_matches_sandbox_dockerfile():
    match = re.search(r"^ARG AWS_PROVIDER_VERSION=(\S+)$", DOCKERFILE.read_text(), re.M)
    assert match, "ARG AWS_PROVIDER_VERSION not found in sandbox/Dockerfile"
    assert match.group(1) == AWS_PROVIDER_VERSION
    assert f'version = "{AWS_PROVIDER_VERSION}"' in render(spec_with_buckets())["versions.tf"]


# --- database.tf ---------------------------------------------------------


def test_database_file_only_with_a_database():
    assert "database.tf" not in render(spec_with_buckets({"name": "data"}))
    files = render(spec_with_db({"name": "main"}))
    assert "database.tf" in files
    assert "aws_db_instance" not in render(spec_with_buckets())["outputs.tf"]
    assert "aws_db_instance.main.address" in files["outputs.tf"]


def arg(block: str, name: str) -> str:
    match = re.search(rf"^  {name}\s+= (.+)$", block, re.M)
    assert match, f"{name} not set"
    return match.group(1)


@pytest.mark.parametrize(
    ("db", "expected"),
    [
        (
            {"name": "main"},
            {
                "engine": '"postgres"', "engine_version": '"16"', "instance_class": '"db.t4g.micro"',
                "allocated_storage": "20", "multi_az": "false", "backup_retention_period": "7",
                "deletion_protection": "true",
            },
        ),
        (
            {
                "name": "main", "engine_version": "15", "instance_class": "db.t4g.medium", "storage_gb": 200,
                "multi_az": True, "backup_days": 0, "deletion_protection": False,
            },
            {
                "engine_version": '"15"', "instance_class": '"db.t4g.medium"', "allocated_storage": "200",
                "multi_az": "true", "backup_retention_period": "0", "deletion_protection": "false",
            },
        ),
    ],
    ids=["defaults", "non-defaults"],
)
def test_database_spec_fields_map_to_arguments(db, expected):
    hcl = render(spec_with_db(db))["database.tf"]
    block = resource_block(hcl, "aws_db_instance", "main")
    assert block is not None
    for name, value in expected.items():
        assert arg(block, name) == value, name


def test_database_security_settings_are_fixed():
    hcl = render(spec_with_db({"name": "main"}))["database.tf"]
    block = resource_block(hcl, "aws_db_instance", "main")
    assert arg(block, "publicly_accessible") == "false"
    assert arg(block, "storage_encrypted") == "true"
    assert arg(block, "manage_master_user_password") == "true"
    assert arg(block, "skip_final_snapshot") == "false"
    assert arg(block, "final_snapshot_identifier") == (
        '"demo-staging-main-final-${formatdate("YYYYMMDDhhmmss", timestamp())}"'
    )
    assert re.search(r"lifecycle \{\n\s+ignore_changes = \[final_snapshot_identifier\]", block)
    assert arg(block, "db_subnet_group_name") == "aws_db_subnet_group.main.name"
    assert arg(block, "vpc_security_group_ids") == "[aws_security_group.main_db.id]"
    assert arg(resource_block(hcl, "aws_db_subnet_group", "main"), "subnet_ids") == "aws_subnet.private[*].id"
    sg = resource_block(hcl, "aws_security_group", "main_db")
    assert arg(sg, "name") == '"infrapilot-demo-staging-main-db"'
    assert not re.search(r"^\s*(ingress|egress)\b", sg, re.M)


# Any argument whose name contains "password", except the managed-password flag.
PASSWORD_ARG = re.compile(r"^\s*(?!manage_master_user_password\b)\w*password\w*\s*=", re.M | re.I)


def password_args(files: dict[str, str]) -> list[str]:
    return [m.group(0) for content in files.values() for m in PASSWORD_ARG.finditer(content)]


@pytest.mark.parametrize("spec_path", SPECS, ids=lambda p: p.stem)
def test_no_password_in_output(spec_path):
    assert password_args(render(load(spec_path))) == []


@pytest.mark.parametrize("line", ['  password = "hunter2"', "  password_wo = var.pw", "  master_password=x"])
def test_password_check_catches_a_password(line):
    files = render(spec_with_db({"name": "main"}))
    files["database.tf"] = files["database.tf"].replace("  username", f"{line}\n  username")
    assert password_args(files)


def test_db_identifier_long_names_fit_and_stay_distinct():
    project = "p" + "a" * 30
    a = db_identifier(project, "staging", "d" + "x" * 30)
    b = db_identifier(project, "staging", "d" + "x" * 29 + "y")
    assert len(a) <= DB_IDENTIFIER_MAX and len(b) <= DB_IDENTIFIER_MAX
    assert a != b
    assert db_identifier("shop", "dev", "main") == "shop-dev-main"


# Valid spec names that sit at the edges of NAME_PATTERN and the AWS rules.
EDGE_NAMES = ["ab", "a-b", "sg-shop", "a1", "x" * 31, "a" + "-b" * 15, "z" + "9" * 30]
# RDS identifiers and snapshot names: letter first, no "--", no trailing "-".
RDS_NAME = re.compile(r"[a-z][a-z0-9]*(-[a-z0-9]+)*")
AWS_NAME_LIMITS = {
    ("aws_db_instance", "identifier"): 63,
    ("aws_db_instance", "final_snapshot_identifier"): 255,
    ("aws_db_subnet_group", "name"): 255,
    ("aws_security_group", "name"): 255,
    ("aws_s3_bucket", "bucket_prefix"): BUCKET_PREFIX_MAX,
}


@pytest.mark.parametrize("project", EDGE_NAMES)
@pytest.mark.parametrize("component", EDGE_NAMES)
def test_edge_case_names_render_within_aws_limits(project, component):
    spec = spec_with_db({"name": component}, name=project, buckets=[{"name": component}])
    files = render(spec)
    seen = set()
    for (rtype, attr), limit in AWS_NAME_LIMITS.items():
        hcl = files["storage.tf" if rtype == "aws_s3_bucket" else "database.tf"]
        block = resource_block(hcl, rtype, component + ("_db" if rtype == "aws_security_group" else ""))
        value = arg(block, attr).strip('"')
        if attr == "final_snapshot_identifier":
            static, _, expr = value.partition("${")
            assert expr == 'formatdate("YYYYMMDDhhmmss", timestamp())}', value
            value = static + "2026" * 3 + "01"  # 14 characters, as formatdate produces
        assert len(value) <= limit, (rtype, attr, value)
        seen.add((rtype, attr))
        if rtype == "aws_db_instance":
            assert RDS_NAME.fullmatch(value), value
        if rtype == "aws_security_group":
            assert value.startswith("infrapilot-")
    assert seen == set(AWS_NAME_LIMITS)
