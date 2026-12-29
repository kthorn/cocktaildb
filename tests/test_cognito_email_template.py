"""Tests for Cognito email verification, SES, and notification logging in template.yaml."""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class _CfnLoader(yaml.SafeLoader):
    """SafeLoader that preserves CloudFormation intrinsic tags as dicts."""


def _cfn_tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {f"!{suffix}": loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {f"!{suffix}": loader.construct_sequence(node)}
    return {f"!{suffix}": loader.construct_mapping(node)}


_CfnLoader.add_multi_constructor("!", _cfn_tag)


def _load_template():
    return yaml.load(
        (ROOT / "template.yaml").read_text(encoding="utf-8"), Loader=_CfnLoader
    )


def test_use_ses_email_defaults_to_false():
    template = _load_template()
    param = template["Parameters"]["UseSesEmail"]
    assert param["Default"] == "false"
    assert set(param["AllowedValues"]) == {"true", "false"}


def test_cognito_verification_uses_link_and_gates_custom_template_to_ses():
    template = _load_template()
    pool_props = template["Resources"]["CognitoUserPoolV3"]["Properties"]

    email_cond, ses_email, default_email = pool_props["EmailConfiguration"]["!If"]
    assert email_cond == "UseSesEmailEnabled"
    assert ses_email["EmailSendingAccount"] == "DEVELOPER"
    assert ":identity/${DomainName}" in ses_email["SourceArn"]["!Sub"]
    assert "@${DomainName}>" in ses_email["From"]["!Sub"]
    assert default_email == {"EmailSendingAccount": "COGNITO_DEFAULT"}

    ver_cond, ses_ver, default_ver = pool_props["VerificationMessageTemplate"]["!If"]
    assert ver_cond == "UseSesEmailEnabled"
    assert ses_ver["DefaultEmailOption"] == "CONFIRM_WITH_LINK"
    assert "{##" in ses_ver["EmailMessageByLink"]
    assert "##}" in ses_ver["EmailMessageByLink"]
    assert ses_ver["EmailSubjectByLink"]
    # Cognito rejects custom EmailMessageByLink / EmailSubjectByLink under COGNITO_DEFAULT.
    assert default_ver == {"DefaultEmailOption": "CONFIRM_WITH_LINK"}


def test_cognito_notification_log_delivery_and_policy():
    template = _load_template()
    resources = template["Resources"]

    log_group = resources["CognitoNotificationLogGroup"]
    assert log_group["Type"] == "AWS::Logs::LogGroup"
    assert log_group["Properties"]["LogGroupName"]["!Sub"].startswith(
        "/aws/vendedlogs/"
    )
    assert log_group["Properties"]["RetentionInDays"] == 30

    policy_res = resources["CognitoNotificationLogGroupPolicy"]
    assert policy_res["Type"] == "AWS::Logs::ResourcePolicy"
    policy_doc = json.loads(policy_res["Properties"]["PolicyDocument"]["!Sub"])
    stmt = policy_doc["Statement"][0]
    assert stmt["Principal"] == {"Service": "delivery.logs.amazonaws.com"}
    assert set(stmt["Action"]) == {"logs:CreateLogStream", "logs:PutLogEvents"}
    assert stmt["Resource"].endswith(":*")

    delivery = resources["CognitoLogDeliveryConfiguration"]
    assert delivery["Type"] == "AWS::Cognito::LogDeliveryConfiguration"
    assert delivery["DependsOn"] == "CognitoNotificationLogGroupPolicy"
    log_cfg = delivery["Properties"]["LogConfigurations"][0]
    assert log_cfg["EventSource"] == "userNotification"
    assert log_cfg["LogLevel"] == "ERROR"
    log_group_arn = log_cfg["CloudWatchLogsConfiguration"]["LogGroupArn"]["!Sub"]
    assert not log_group_arn.endswith(":*")


def test_ses_identity_and_dns_records_are_prod_only_and_avoid_apex_txt():
    template = _load_template()
    resources = template["Resources"]

    identity = resources["SesEmailIdentity"]
    assert identity["Type"] == "AWS::SES::EmailIdentity"
    assert identity["Condition"] == "CreateSesResources"
    assert identity["Properties"]["DkimAttributes"] == {"SigningEnabled": True}
    mail_from = identity["Properties"]["MailFromAttributes"]
    assert mail_from["MailFromDomain"] == {"!Sub": "mail.${DomainName}"}
    assert mail_from["BehaviorOnMxFailure"] == "USE_DEFAULT_VALUE"

    dns = resources["SesDnsRecords"]
    assert dns["Type"] == "AWS::Route53::RecordSetGroup"
    assert dns["Condition"] == "CreateSesResources"
    record_sets = dns["Properties"]["RecordSets"]

    dkim_records = [r for r in record_sets if r["Type"] == "CNAME"]
    assert len(dkim_records) == 3
    for idx, rec in enumerate(dkim_records, start=1):
        assert rec["Name"] == {"!GetAtt": f"SesEmailIdentity.DkimDNSTokenName{idx}"}
        assert rec["ResourceRecords"] == [
            {"!GetAtt": f"SesEmailIdentity.DkimDNSTokenValue{idx}"}
        ]

    # Apex mixology.tools already has an unmanaged TXT record; SPF must live on mail.${DomainName}.
    txt_names = [r["Name"]["!Sub"] for r in record_sets if r["Type"] == "TXT"]
    assert "${DomainName}" not in txt_names
    assert "mail.${DomainName}" in txt_names
    assert "_dmarc.${DomainName}" in txt_names

    mx_records = [r for r in record_sets if r["Type"] == "MX"]
    assert len(mx_records) == 1
    assert mx_records[0]["Name"] == {"!Sub": "mail.${DomainName}"}
