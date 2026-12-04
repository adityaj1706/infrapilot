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


def data_block(hcl: str, dtype: str, name: str) -> str:
    match = re.search(rf'^data "{dtype}" "{name}" \{{\n(.*?)^\}}', hcl, re.M | re.S)
    assert match, f"data {dtype}.{name} not found"
    return match.group(1)


def test_fixture_specs_exist():
    assert [p.stem for p in SPECS] == [
        "api-stack", "base-network", "internal-api", "shop-data", "site-assets", "two-services"
    ]


@pytest.mark.parametrize("spec_path", SPECS, ids=lambda p: p.stem)
def test_golden_files(spec_path):
    golden_dir = FIXTURES / "golden" / spec_path.stem
    files = render(load(spec_path))
    if os.environ.get("UPDATE_GOLDEN") == "1":
        golden_dir.mkdir(parents=True, exist_ok=True)
        for old in golden_dir.glob("*.tf"):
            old.unlink()
        for name, content in files.items():
            # Force LF so goldens are byte-identical across OSes (CI runs on Linux).
            (golden_dir / name).write_text(content, newline="\n")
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
    # variables.tf and service_<name>.tf appear only when there is a service.
    both = render(spec_with_db({"name": "main"}, buckets=[{"name": "data"}]))
    assert list(both) == [
        "versions.tf", "providers.tf", "network.tf", "database.tf", "storage.tf", "outputs.tf"
    ]
    assert "variables.tf" not in both


def spec_with_service(service: dict, **over) -> InfraSpec:
    data = {"name": "demo", "network": {"nat_gateway": "single"}, "services": [service]}
    data.update(over)
    return InfraSpec.model_validate(data)


def test_service_files_are_named_per_service_and_ordered():
    files = render(spec_with_service({"name": "api"}))
    assert list(files) == [
        "versions.tf", "providers.tf", "variables.tf", "network.tf", "service_api.tf", "outputs.tf"
    ]
    # One file per service, each named service_<name>.tf; names come from the spec.
    two = render(InfraSpec.model_validate({
        "name": "demo", "network": {"nat_gateway": "single"},
        "services": [{"name": "api"}, {"name": "web-ui"}],
    }))
    assert "service_api.tf" in two and "service_web-ui.tf" in two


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


# --- service.tf ----------------------------------------------------------


def service_file(service: dict, **over) -> str:
    files = render(spec_with_service(service, **over))
    return files[f"service_{service['name']}.tf"]


def test_variables_only_with_services_and_name_the_image_and_cert():
    assert "variables.tf" not in render(spec_with_buckets({"name": "data"}))
    variables = render(spec_with_service({"name": "api"}))["variables.tf"]
    assert 'variable "api_image"' in variables
    assert 'variable "api_certificate_arn"' in variables
    assert "default     = null" in variables  # the certificate is optional
    # A hyphenated service name becomes a valid Terraform identifier.
    hyphen = render(spec_with_service({"name": "web-ui"}))["variables.tf"]
    assert 'variable "web_ui_image"' in hyphen


def test_public_service_gets_an_internet_facing_alb():
    hcl = service_file({"name": "api", "public": True})
    alb = resource_block(hcl, "aws_lb", "api")
    assert arg(alb, "internal") == "false"
    assert arg(alb, "subnets") == "aws_subnet.public[*].id"
    ingress = resource_block(hcl, "aws_vpc_security_group_ingress_rule", "api_alb_http")
    assert arg(ingress, "cidr_ipv4") == '"0.0.0.0/0"'


def test_internal_service_gets_an_internal_alb_closed_to_the_internet():
    hcl = service_file({"name": "api", "public": False})
    alb = resource_block(hcl, "aws_lb", "api")
    assert arg(alb, "internal") == "true"
    assert arg(alb, "subnets") == "aws_subnet.private[*].id"
    # failing-input guard: an internal ALB never admits 0.0.0.0/0.
    assert "0.0.0.0/0" not in resource_block(hcl, "aws_vpc_security_group_ingress_rule", "api_alb_http")


def test_tasks_run_in_private_subnets_without_a_public_ip():
    hcl = service_file({"name": "api", "public": True})
    svc = resource_block(hcl, "aws_ecs_service", "api")
    netcfg = re.search(r"network_configuration \{(.*?)\}", svc, re.S).group(1)
    assert "aws_subnet.private[*].id" in netcfg
    assert re.search(r"assign_public_ip\s+= false", netcfg)


def test_autoscaling_wires_min_max_and_target_cpu():
    hcl = service_file({"name": "api", "autoscaling": {"min": 2, "max": 7, "target_cpu": 45}})
    target = resource_block(hcl, "aws_appautoscaling_target", "api")
    assert arg(target, "min_capacity") == "2" and arg(target, "max_capacity") == "7"
    assert arg(resource_block(hcl, "aws_ecs_service", "api"), "desired_count") == "2"
    policy = resource_block(hcl, "aws_appautoscaling_policy", "api_cpu")
    assert "ECSServiceAverageCPUUtilization" in policy
    assert re.search(r"target_value\s+= 45", policy)


def test_container_image_and_cpu_memory_come_from_the_spec():
    hcl = service_file({"name": "api", "cpu": 512, "memory": 1024, "port": 8080})
    task = resource_block(hcl, "aws_ecs_task_definition", "api")
    assert arg(task, "cpu") == '"512"' and arg(task, "memory") == '"1024"'
    assert "var.api_image" in task
    assert '"containerPort": 8080' in task or "containerPort = 8080" in task


def test_certificate_adds_https_and_turns_http_into_a_redirect():
    hcl = service_file({"name": "api"})
    https = resource_block(hcl, "aws_lb_listener", "api_https")
    assert https is not None
    assert "var.api_certificate_arn == null ? 0 : 1" in https  # no cert -> no HTTPS listener
    # One HTTP listener: it forwards with no certificate and only redirects with one.
    http = resource_block(hcl, "aws_lb_listener", "api_http")
    assert arg(http, "protocol") == '"HTTP"'
    forward, redirect = http.split('dynamic "default_action"')[1:]
    assert "var.api_certificate_arn == null ? [1] : []" in forward
    assert "aws_lb_target_group.api.arn" in forward
    assert "var.api_certificate_arn == null ? [] : [1]" in redirect
    assert '"HTTPS"' in redirect and '"HTTP_301"' in redirect and "target_group" not in redirect
    # The service waits for whichever listener forwards to it.
    service = resource_block(hcl, "aws_ecs_service", "api")
    assert "aws_lb_listener.api_http, aws_lb_listener.api_https" in service


def test_database_security_group_admits_only_the_service():
    files = render(InfraSpec.model_validate({
        "name": "demo", "network": {"nat_gateway": "single"},
        "services": [{"name": "api"}], "databases": [{"name": "main"}],
    }))
    rule = resource_block(files["service_api.tf"], "aws_vpc_security_group_ingress_rule", "api_to_main")
    assert arg(rule, "security_group_id") == "aws_security_group.main_db.id"
    assert arg(rule, "referenced_security_group_id") == "aws_security_group.api_svc.id"
    assert arg(rule, "from_port") == "5432" and arg(rule, "to_port") == "5432"
    # No ingress rule to the database without a service (the database.tf stays closed).
    db_only = render(spec_with_db({"name": "main"}))
    assert 'resource "aws_vpc_security_group_ingress_rule"' not in db_only.get("database.tf", "")
    assert not any(k.startswith("service_") for k in db_only)


@pytest.mark.parametrize(
    ("mode", "present", "absent"),
    [
        ("read", ["s3:GetObject", "s3:ListBucket"], ["s3:PutObject", "s3:DeleteObject"]),
        ("read_write", ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"], []),
    ],
)
def test_grant_becomes_least_privilege_iam_on_the_task_role(mode, present, absent):
    files = render(InfraSpec.model_validate({
        "name": "demo", "network": {"nat_gateway": "single"},
        "services": [{"name": "api"}], "buckets": [{"name": "data"}],
        "grants": [{"service": "api", "bucket": "data", "mode": mode}],
    }))
    hcl = files["service_api.tf"]
    # The grant policy attaches to the task role, not the execution role.
    pol = resource_block(hcl, "aws_iam_role_policy", "api_grant_data")
    assert arg(pol, "role") == "aws_iam_role.api_task.id"
    body = hcl[hcl.index("api_grant_data"):]
    for action in present:
        assert action in body, action
    for action in absent:
        assert action not in body, action
    # The grant is scoped to the bucket's ARN, not "*".
    assert "aws_s3_bucket.data.arn" in body


def test_tasks_may_send_only_https_out_and_postgres_to_their_database():
    files = render(InfraSpec.model_validate({
        "name": "demo", "network": {"nat_gateway": "single"},
        "services": [{"name": "api"}], "databases": [{"name": "main"}],
    }))
    hcl = files["service_api.tf"]
    egress = re.findall(r'^resource "aws_vpc_security_group_egress_rule" "api_svc[^"]*"', hcl, re.M)
    assert len(egress) == 2  # nothing else leaves the tasks
    https = resource_block(hcl, "aws_vpc_security_group_egress_rule", "api_svc_https")
    assert arg(https, "ip_protocol") == '"tcp"' and arg(https, "from_port") == "443"
    assert arg(https, "to_port") == "443"
    pg = resource_block(hcl, "aws_vpc_security_group_egress_rule", "api_svc_to_main")
    assert arg(pg, "referenced_security_group_id") == "aws_security_group.main_db.id"
    assert arg(pg, "from_port") == "5432" and "cidr_ipv4" not in pg
    assert '"-1"' not in hcl  # no all-protocol rule anywhere
    # Without a database there is no PostgreSQL rule.
    alone = render(spec_with_service({"name": "api"}))["service_api.tf"]
    assert "api_svc_to_" not in alone and "api_svc_https" in alone


def test_two_services_each_reach_the_database_and_only_their_own_grants():
    files = render(load(FIXTURES / "specs" / "two-services.json"))
    api, worker = files["service_api.tf"], files["service_worker.tf"]
    # The one database admits each service through its own rule.
    for name, hcl in (("api", api), ("worker", worker)):
        rule = resource_block(hcl, "aws_vpc_security_group_ingress_rule", f"{name}_to_orders")
        assert arg(rule, "referenced_security_group_id") == f"aws_security_group.{name}_svc.id"
    # Grants attach to their own service's task role only.
    assert "aws_s3_bucket.reports" not in api  # api has no grant on reports
    reports = resource_block(worker, "aws_iam_role_policy", "worker_grant_reports")
    assert arg(reports, "role") == "aws_iam_role.worker_task.id"
    assert "s3:PutObject" not in data_block(worker, "aws_iam_policy_document", "worker_grant_uploads")
    assert "s3:PutObject" in data_block(worker, "aws_iam_policy_document", "worker_grant_reports")
    # Separate load balancers, variables and outputs; names do not collide.
    for name in ("api", "worker"):
        assert f'variable "{name}_image"' in files["variables.tf"]
    assert "service_api_alb_dns_name" in files["outputs.tf"]
    assert "service_worker_alb_dns_name" in files["outputs.tf"]


def test_no_grant_policy_without_a_grant():
    hcl = render(InfraSpec.model_validate({
        "name": "demo", "network": {"nat_gateway": "single"},
        "services": [{"name": "api"}], "buckets": [{"name": "data"}],
    }))["service_api.tf"]
    # The inline grant policy and its policy document are absent (the execution
    # role's managed-policy attachment is a different resource type).
    assert 'resource "aws_iam_role_policy"' not in hcl
    assert "aws_iam_policy_document" in hcl  # the assume-role doc is still there
    assert "_grant_" not in hcl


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


# ALB/target-group names cap at 32, IAM role names at 64; a name may not start
# with the AWS-reserved "internal-" prefix. ELB_NAME also forbids "--".
ELB_NAME = re.compile(r"[a-zA-Z0-9]+(-[a-zA-Z0-9]+)*")


@pytest.mark.parametrize("project", EDGE_NAMES)
@pytest.mark.parametrize("service", EDGE_NAMES)
def test_service_names_render_within_aws_limits(project, service):
    hcl = render(spec_with_service({"name": service}, name=project, environment="staging"))[
        f"service_{service}.tf"
    ]
    lb_name = arg(resource_block(hcl, "aws_lb", service), "name").strip('"')
    tg_name = arg(resource_block(hcl, "aws_lb_target_group", service), "name").strip('"')
    for name in (lb_name, tg_name):
        assert len(name) <= 32, name
        assert ELB_NAME.fullmatch(name) and not name.startswith("internal-"), name
    for role in (f"{service}_exec", f"{service}_task"):
        rname = arg(resource_block(hcl, "aws_iam_role", role), "name").strip('"')
        assert len(rname) <= 64 and RDS_NAME.fullmatch(rname), rname
