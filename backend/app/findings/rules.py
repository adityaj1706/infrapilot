"""How each Checkov check is classified, and why.

Checkov run offline reports no severity, so the severity is ours. Every
entry carries a reason; the `accepted_baseline` reasons are the documented
baseline (blueprint section 5) and are listed in the PR body later.

Check IDs and their meanings were checked against Checkov 3.4.11 in the
sandbox image (`checkov --list --framework terraform`).

A check with no entry is `llm_fix`: no rule exists for it. LLM repair is P1,
so for now such findings stay open and are shown to the user.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.findings.models import Decision, Finding, FindingClass
from app.spec.models import InfraSpec

C = FindingClass
Severity = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class Rule:
    finding_class: FindingClass
    severity: Severity
    reason: str


# `auto_fix` entries name the spec field a repair changes (Task 12). When the
# user stated that field explicitly, the requirement lock turns the finding
# into a user decision instead (for example a bucket the user asked to make public).
RULES: dict[str, Rule] = {
    # --- buckets: fixable through /buckets/N/{versioning,public_read}
    "CKV_AWS_21": Rule(C.AUTO_FIX, "medium", "versioning off: set versioning = true"),
    "CKV_AWS_54": Rule(C.AUTO_FIX, "high", "public policy not blocked: set public_read = false"),
    "CKV_AWS_56": Rule(C.AUTO_FIX, "high", "public buckets not restricted: set public_read = false"),
    "CKV2_AWS_6": Rule(C.AUTO_FIX, "high", "no full public access block: set public_read = false"),
    "CKV_AWS_70": Rule(C.AUTO_FIX, "high", "bucket policy allows any principal: set public_read = false"),
    # --- databases: fixable through /databases/N/{backup_days,deletion_protection}
    "CKV_AWS_133": Rule(C.AUTO_FIX, "medium", "no backups: set backup_days above 0"),
    "CKV_AWS_293": Rule(C.AUTO_FIX, "medium", "deletion protection off: set deletion_protection = true"),
    # Multi-AZ roughly doubles the database cost: the user decides.
    "CKV_AWS_157": Rule(C.NEEDS_USER, "low", "Multi-AZ off: doubles the database cost if enabled"),
    # --- services (ECS Fargate + ALB). An HTTPS listener needs an ACM
    # certificate the user owns, so the HTTP-only defaults are a user decision
    # (blueprint section 5); the remaining service checks are baseline for a
    # generated stack. No service field is tunable, so none is auto_fix.
    "CKV_AWS_2": Rule(C.NEEDS_USER, "medium",
                       "ALB serves HTTP: add an HTTPS listener by setting the service certificate ARN"),
    "CKV_AWS_103": Rule(C.NEEDS_USER, "medium",
                         "TLS 1.2 applies once an HTTPS listener exists; set the service certificate ARN"),
    "CKV2_AWS_20": Rule(C.NEEDS_USER, "medium",
                         "HTTP redirects to HTTPS only once the service certificate ARN is set"),
    "CKV_AWS_91": Rule(C.ACCEPTED_BASELINE, "low",
                        "ALB access logging needs a separate log bucket the user owns"),
    "CKV2_AWS_28": Rule(C.ACCEPTED_BASELINE, "low",
                         "a WAF web ACL is a separate, billed service the user attaches"),
    "CKV_AWS_150": Rule(C.ACCEPTED_BASELINE, "low",
                         "load balancer deletion protection would block tearing down a generated stack"),
    "CKV_AWS_260": Rule(C.ACCEPTED_BASELINE, "low",
                         "a public load balancer accepts internet traffic on port 80 by design"),
    "CKV_AWS_158": Rule(C.ACCEPTED_BASELINE, "low",
                         "log group uses AWS-managed encryption; a customer KMS key is not a default"),
    "CKV_AWS_338": Rule(C.ACCEPTED_BASELINE, "low",
                         "a one-year log retention is a cost and compliance choice the user owns"),
    "CKV_AWS_336": Rule(C.ACCEPTED_BASELINE, "low",
                         "a read-only root filesystem depends on the container image the user supplies"),
    "CKV_AWS_378": Rule(C.ACCEPTED_BASELINE, "low",
                         "backend traffic to tasks is HTTP; TLS terminates at the load balancer"),
    # --- accepted baseline: out of scope for a generated dev/staging stack
    "CKV2_AWS_11": Rule(C.ACCEPTED_BASELINE, "low",
                         "VPC flow logs need a log destination and retention policy the user owns"),
    "CKV_AWS_394": Rule(C.ACCEPTED_BASELINE, "low",
                         "zones are chosen by name from the region; pinning zone IDs is not modelled"),
    "CKV_AWS_18": Rule(C.ACCEPTED_BASELINE, "low",
                        "S3 access logging needs a separate log bucket the user owns"),
    "CKV_AWS_144": Rule(C.ACCEPTED_BASELINE, "low",
                         "cross-region replication doubles storage cost; not a default"),
    "CKV_AWS_145": Rule(C.ACCEPTED_BASELINE, "low",
                         "encrypted with S3-managed keys (SSE-S3); a customer KMS key is not a default"),
    "CKV2_AWS_61": Rule(C.ACCEPTED_BASELINE, "low",
                         "lifecycle rules depend on data the user stores; none is assumed"),
    "CKV2_AWS_62": Rule(C.ACCEPTED_BASELINE, "low",
                         "event notifications need a target the stack does not create"),
    "CKV_AWS_353": Rule(C.ACCEPTED_BASELINE, "low", "Performance Insights is optional monitoring"),
    "CKV_AWS_118": Rule(C.ACCEPTED_BASELINE, "low",
                         "enhanced monitoring needs an extra IAM role; optional monitoring"),
    "CKV_AWS_129": Rule(C.ACCEPTED_BASELINE, "low",
                         "log exports to CloudWatch are optional and billed"),
    "CKV2_AWS_30": Rule(C.ACCEPTED_BASELINE, "low",
                         "query logging is optional and can log sensitive data"),
    "CKV_AWS_161": Rule(C.ACCEPTED_BASELINE, "low",
                         "access uses the RDS-managed master password, not IAM authentication"),
    "CKV_AWS_226": Rule(C.ACCEPTED_BASELINE, "low",
                         "the engine version is pinned on purpose; minor upgrades are the user's call"),
}

# Checks that were `auto_fix` rules but can never fire on our templates, for
# any spec (verified against Checkov 3.4.11 by
# tests/integration/test_rule_liveness_docker.py). They are not in RULES, so
# they classify nothing; if one ever fires (a template or Checkov change), it
# arrives as `llm_fix` and that test fails, saying which rule to restore.
RETIRED: dict[str, str] = {
    "CKV_AWS_19": "passes any bucket without an explicit encryption configuration, since S3 "
                  "encrypts every new object with SSE-S3 by default; encryption = false only "
                  "omits that configuration, so the check cannot fail on our templates",
    "CKV_AWS_20": "inspects a bucket ACL; the templates never set one",
    "CKV_AWS_57": "inspects a bucket ACL; the templates never set one",
    "CKV_AWS_53": "the templates set block_public_acls = true for every bucket, public or not",
    "CKV_AWS_55": "the templates set ignore_public_acls = true for every bucket, public or not",
}

NO_RULE = Rule(C.LLM_FIX, "medium", "no rule for this check")


def classify(check_id: str) -> Rule:
    return RULES.get(check_id, NO_RULE)


NO_AUTOMATIC_FIX = "No automatic fix: it costs money or needs something only you can provide."
PROD_PUBLIC_LB = "Public load balancer in prod: a skip that is baseline in dev and staging is your call here."


def decision_for(rule: Rule) -> Decision | None:
    """The decision a rule's class implies on its own (before the lock or the spec)."""
    if rule.finding_class is C.NEEDS_USER:
        return Decision(kind="no_automatic_fix", detail=NO_AUTOMATIC_FIX)
    return None


# A public load balancer in production: these baseline skips become the user's
# decision, because the stack faces the internet with real traffic. Dev and
# staging keep the baseline. Medium, like the HTTP-only findings; like every
# open finding that is not baseline, approval needs it accepted (Task 16).
PUBLIC_PROD_LB: dict[str, Rule] = {
    "CKV2_AWS_28": Rule(C.NEEDS_USER, "medium",
                         "public production load balancer has no WAF web ACL: attach one or accept"),
    "CKV_AWS_91": Rule(C.NEEDS_USER, "medium",
                        "public production load balancer has no access logs: add a log bucket or accept"),
}


def classify_for_spec(spec: InfraSpec, findings: list[Finding]) -> list[Finding]:
    """Findings whose class depends on the spec, not only on the check.

    Only the checks in PUBLIC_PROD_LB, only in `prod`, and only on the load
    balancer of a public service (`aws_lb.<service name>`) change class.
    """
    if spec.environment != "prod":
        return findings
    public_lbs = {f"aws_lb.{s.name}" for s in spec.services if s.public}
    out = []
    for f in findings:
        rule = PUBLIC_PROD_LB.get(f.check_id)
        if f.tool == "checkov" and rule is not None and f.resource in public_lbs:
            f = f.model_copy(update={
                "finding_class": rule.finding_class, "severity": rule.severity, "reason": rule.reason,
                "decision": Decision(kind="prod_public_lb", detail=PROD_PUBLIC_LB),
            })
        out.append(f)
    return out
