import os
import re
from pathlib import Path

import pytest
from jinja2 import UndefinedError

from app.spec.models import InfraSpec
from app.terraform import renderer
from app.terraform.renderer import BUCKET_PREFIX_MAX, bucket_prefix, render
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


def resource_block(hcl: str, rtype: str, name: str) -> str | None:
    match = re.search(rf'^resource "{rtype}" "{name}" \{{\n(.*?)^\}}', hcl, re.M | re.S)
    return match.group(1) if match else None


def test_two_fixture_specs_exist():
    assert [p.stem for p in SPECS] == ["base-network", "site-assets"]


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


def test_file_names_come_from_fixed_set_and_storage_only_with_buckets():
    without = render(spec_with_buckets())
    assert list(without) == ["versions.tf", "providers.tf", "network.tf", "outputs.tf"]
    with_bucket = render(spec_with_buckets({"name": "data"}))
    assert list(with_bucket) == list(renderer.OUTPUT_FILES)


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


@pytest.mark.parametrize("project", ["xn--shop", "sthree-shop", "amzn-s3-demo-shop"])
def test_reserved_bucket_prefix_rejected(project):
    spec = InfraSpec.model_validate(
        {"name": project, "network": {"nat_gateway": "none"}, "buckets": [{"name": "data"}]}
    )
    with pytest.raises(ValueError, match="reserved"):
        render(spec)


@pytest.mark.parametrize(
    "extra",
    [
        {"services": [{"name": "api"}]},
        {"databases": [{"name": "main"}]},
    ],
)
def test_unimplemented_components_raise(extra):
    spec = InfraSpec.model_validate({"name": "demo", **extra})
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
