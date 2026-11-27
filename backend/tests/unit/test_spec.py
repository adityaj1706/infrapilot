import pytest
from pydantic import ValidationError

from app.spec.models import InfraSpec, resolve_pointer


def example() -> dict:
    return {
        "name": "orders-api",
        "services": [{"name": "api", "autoscaling": {"min": 1, "max": 4}}],
        "databases": [{"name": "main"}],
        "buckets": [{"name": "uploads"}],
        "grants": [{"service": "api", "bucket": "uploads", "mode": "read_write"}],
        "explicit": ["/databases/0/engine", "/buckets/0"],
    }


def test_example_spec_is_valid_and_gets_defaults():
    spec = InfraSpec.model_validate(example())
    assert spec.region == "us-east-1"
    assert spec.buckets[0].encryption is True
    assert spec.has_components


@pytest.mark.parametrize(
    "bad_name",
    ["Orders", "1api", "a", "api_1", 'x"}\nresource "aws_iam_user" "p" {', "a" * 40],
)
def test_names_that_could_break_hcl_are_rejected(bad_name):
    data = example()
    data["buckets"][0]["name"] = bad_name
    with pytest.raises(ValidationError):
        InfraSpec.model_validate(data)


def test_unknown_field_is_rejected():
    data = example()
    data["databases"][0]["publicly_accessible"] = True
    with pytest.raises(ValidationError):
        InfraSpec.model_validate(data)


def test_component_limits():
    data = example()
    data["databases"].append({"name": "second"})
    with pytest.raises(ValidationError):
        InfraSpec.model_validate(data)


def test_duplicate_names_rejected():
    data = example()
    data["buckets"].append({"name": "uploads"})
    with pytest.raises(ValidationError, match="duplicate bucket"):
        InfraSpec.model_validate(data)


def test_grant_must_reference_existing_components():
    data = example()
    data["grants"][0]["bucket"] = "missing"
    with pytest.raises(ValidationError, match="unknown bucket"):
        InfraSpec.model_validate(data)


def test_autoscaling_max_below_min_rejected():
    data = example()
    data["services"][0]["autoscaling"] = {"min": 5, "max": 2}
    with pytest.raises(ValidationError):
        InfraSpec.model_validate(data)


def test_service_requires_nat():
    data = example()
    data["network"] = {"nat_gateway": "none"}
    with pytest.raises(ValidationError, match="nat_gateway"):
        InfraSpec.model_validate(data)


def test_explicit_pointer_must_resolve():
    data = example()
    data["explicit"] = ["/databases/3/engine"]
    with pytest.raises(ValidationError, match="does not resolve"):
        InfraSpec.model_validate(data)


def test_spec_hash_ignores_notes_but_tracks_infrastructure():
    a = InfraSpec.model_validate(example())
    noted = example()
    noted["assumptions"] = ["Region defaulted"]
    changed = example()
    changed["databases"][0]["multi_az"] = True
    assert a.spec_hash() == InfraSpec.model_validate(noted).spec_hash()
    assert a.spec_hash() != InfraSpec.model_validate(changed).spec_hash()


def test_resolve_pointer():
    data = {"buckets": [{"name": "a"}]}
    assert resolve_pointer(data, "/buckets/0/name") == "a"
    for bad in ["buckets/0", "/buckets/1", "/buckets/x", "/buckets/0/name/more", "/"]:
        with pytest.raises(ValueError):
            resolve_pointer(data, bad)


@pytest.mark.parametrize(
    ("bad_name", "rule"),
    [
        ("shop--data", "consecutive hyphens"),
        ("shop-", "end with a hyphen"),
        ("xn--shop", "consecutive hyphens"),
        ("sthree-shop", "S3-reserved prefix"),
        ("amzn-s3-demo-shop", "S3-reserved prefix"),
    ],
)
@pytest.mark.parametrize("where", ["project", "bucket", "database", "service"])
def test_aws_name_rules_rejected_with_named_rule(bad_name, rule, where):
    data = example()
    if where == "project":
        data["name"] = bad_name
    else:
        data[f"{where}s"][0]["name"] = bad_name
        data["grants"] = []
    with pytest.raises(ValidationError, match=rule):
        InfraSpec.model_validate(data)


@pytest.mark.parametrize(
    "good_name",
    ["sg-shop", "a-b", "ab", "x" * 31, "a" + "-b" * 15, "xn-shop", "sthree", "amzn-s3-demo", "s3-shop"],
)
def test_close_but_valid_names_accepted(good_name):
    data = example()
    data["name"] = good_name
    data["databases"][0]["name"] = good_name
    assert InfraSpec.model_validate(data).name == good_name
