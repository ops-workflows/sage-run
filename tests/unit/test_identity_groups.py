from __future__ import annotations

import logging

import pytest
import yaml

from shared.lib.platform_secrets import (
    load_identity_sign_out_url,
    load_user_identity_config,
    map_external_identity_groups,
)

pytestmark = pytest.mark.unit


def test_maps_external_memberships_to_canonical_application_groups(tmp_path):
    config = tmp_path / "platform-config.yaml"
    config.write_text(
        """
identity:
  group_mapping:
    platform-admin:
      - entra-platform-admins
    workflow-operator:
      - entra-workflow-operators
    task-viewer:
      - entra-task-readers
    unknown-group:
      - entra-unknown
""".lstrip(),
        encoding="utf-8",
    )

    groups = map_external_identity_groups(
        str(config),
        ["entra-task-readers", "unrelated", "entra-platform-admins", "entra-task-readers"],
    )

    assert groups == ["platform-admin", "task-viewer"]


@pytest.mark.parametrize(
    "config_text",
    [
        "config: {}\n",
        "identity: []\n",
        "identity:\n  group_mapping: invalid\n",
        "identity:\n  group_mapping:\n    task-viewer: entra-task-readers\n",
    ],
)
def test_missing_or_invalid_mapping_returns_no_application_groups(tmp_path, config_text, caplog):
    config = tmp_path / "platform-config.yaml"
    config.write_text(config_text, encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        groups = map_external_identity_groups(str(config), ["entra-task-readers"])

    assert groups == []


def test_missing_platform_config_returns_no_application_groups(tmp_path):
    groups = map_external_identity_groups(str(tmp_path / "missing.yaml"), ["entra-platform-admins"])

    assert groups == []


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        (
            "/oauth2/sign_out?rd=https%3A%2F%2Fidp.example.com%2Ft%2Foauth2%2Fv2.0%2Flogout",
            "/oauth2/sign_out?rd=https%3A%2F%2Fidp.example.com%2Ft%2Foauth2%2Fv2.0%2Flogout",
        ),
        ("https://auth.example.com/logout", "https://auth.example.com/logout"),
        ("http://localhost:4180/oauth2/sign_out", "http://localhost:4180/oauth2/sign_out"),
        ("  /logout  ", "/logout"),
        ("", None),
        ("//evil.example.com/logout", None),
        ("/\\evil.example.com", None),
        ("/\n/evil.example.com", None),
        ("/\t/evil.example.com", None),
        ("https://auth.example.com/\nlogout", None),
        ("https://:80", None),
        ("https://user@", None),
        ("javascript:alert(1)", None),
    ],
)
def test_load_identity_sign_out_url_validates_target(tmp_path, raw_url, expected):
    config = tmp_path / "platform-config.yaml"
    config.write_text(yaml.safe_dump({"identity": {"sign_out_url": raw_url}}), encoding="utf-8")

    assert load_identity_sign_out_url(str(config)) == expected


def test_load_user_identity_config_returns_groups_and_sign_out_url(tmp_path):
    config = tmp_path / "platform-config.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "identity": {
                    "sign_out_url": "/oauth2/sign_out",
                    "group_mapping": {"platform-admin": ["idp-admins"]},
                }
            }
        ),
        encoding="utf-8",
    )

    assert load_user_identity_config(str(config), ["idp-admins"]) == (["platform-admin"], "/oauth2/sign_out")


def test_load_identity_sign_out_url_handles_missing_or_non_string(tmp_path, caplog):
    missing = tmp_path / "missing.yaml"
    assert load_identity_sign_out_url(str(missing)) is None

    invalid = tmp_path / "invalid.yaml"
    invalid.write_text("identity:\n  sign_out_url: [bad]\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert load_identity_sign_out_url(str(invalid)) is None
