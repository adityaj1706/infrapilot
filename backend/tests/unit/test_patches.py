from app.spec.models import InfraSpec
from app.spec.patches import Patch, apply_patches, is_locked


def spec(explicit=None, **bucket) -> InfraSpec:
    return InfraSpec.model_validate(
        {
            "name": "demo",
            "databases": [{"name": "main"}],
            "buckets": [{"name": "uploads", "encryption": False, **bucket}],
            "explicit": explicit or [],
        }
    )


def test_tunable_patch_is_applied_without_mutating_input():
    original = spec()
    result = apply_patches(original, [Patch(path="/buckets/0/encryption", value=True)])
    assert result.spec.buckets[0].encryption is True
    assert original.buckets[0].encryption is False
    assert len(result.applied) == 1 and not result.rejected


def test_patch_outside_vocabulary_is_rejected():
    result = apply_patches(spec(), [Patch(path="/region", value="eu-west-1")])
    assert result.rejected[0].why == "not_tunable"
    assert result.spec.region == "us-east-1"


def test_user_explicit_field_is_locked():
    locked = spec(explicit=["/buckets/0/encryption"])
    result = apply_patches(locked, [Patch(path="/buckets/0/encryption", value=True)])
    assert result.rejected[0].why == "locked_by_user"
    assert result.spec.buckets[0].encryption is False


def test_lock_on_parent_covers_children():
    locked = spec(explicit=["/buckets/0"])
    result = apply_patches(locked, [Patch(path="/buckets/0/versioning", value=False)])
    assert result.rejected[0].why == "locked_by_user"


def test_lock_matches_whole_segments_only():
    assert is_locked("/buckets/1/encryption", ["/buckets/1"])
    assert not is_locked("/buckets/10/encryption", ["/buckets/1"])


def test_missing_path_is_rejected():
    result = apply_patches(spec(), [Patch(path="/buckets/5/encryption", value=True)])
    assert result.rejected[0].why == "no_such_path"


def test_wrong_type_and_out_of_range_values_are_rejected():
    result = apply_patches(
        spec(),
        [
            Patch(path="/buckets/0/encryption", value="true"),
            Patch(path="/buckets/0/encryption", value=1),
            Patch(path="/databases/0/storage_gb", value=5000),
        ],
    )
    assert [r.why for r in result.rejected] == ["invalid_value"] * 3
    assert not result.applied


def test_no_op_patch_is_rejected():
    result = apply_patches(spec(), [Patch(path="/buckets/0/versioning", value=True)])
    assert result.rejected[0].why == "no_change"


def test_one_bad_patch_does_not_block_a_good_one():
    result = apply_patches(
        spec(),
        [
            Patch(path="/name", value="hacked"),
            Patch(path="/databases/0/multi_az", value=True),
        ],
    )
    assert len(result.applied) == 1 and len(result.rejected) == 1
    assert result.spec.databases[0].multi_az is True
    assert result.spec.name == "demo"
