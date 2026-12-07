"""Static checks on template.yaml that cfn-lint does not cover: least privilege
and the settings the code relies on (partial batch responses, redrive)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

TEMPLATE = Path(__file__).parent.parent / "template.yaml"


class _CfnLoader(yaml.SafeLoader):
    """SafeLoader that keeps CloudFormation intrinsics (!Ref, !Sub, ...) as plain data."""


def _intrinsic(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {suffix: value}


_CfnLoader.add_multi_constructor("!", _intrinsic)


@pytest.fixture(scope="module")
def resources() -> dict[str, Any]:
    return yaml.load(TEMPLATE.read_text(encoding="utf-8"), Loader=_CfnLoader)["Resources"]  # noqa: S506


def statements(fn: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for policy in fn["Properties"]["Policies"] for s in policy["Statement"]]


def secret_scopes(fn: dict[str, Any]) -> set[str]:
    scopes = set()
    for st in statements(fn):
        if st["Action"] == "secretsmanager:GetSecretValue":
            res = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
            scopes |= {r["Sub"].rsplit("/", 1)[-1] for r in res}
    return scopes


FUNCTIONS = ["IngestFunction", "WorkerFunction", "FulfillmentFunction"]


@pytest.mark.parametrize("name", FUNCTIONS)
def test_no_wildcard_actions_or_resources(resources: dict[str, Any], name: str) -> None:
    for st in statements(resources[name]):
        actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        assert all("*" not in a for a in actions), st
        assert st["Resource"] != "*", st


def test_each_function_reads_only_its_secrets(resources: dict[str, Any]) -> None:
    assert secret_scopes(resources["IngestFunction"]) == {"webhook-*"}
    assert secret_scopes(resources["WorkerFunction"]) == {"erp-*"}
    assert secret_scopes(resources["FulfillmentFunction"]) == {"webhook-*", "storefront-*"}


def test_no_secrets_in_environment(resources: dict[str, Any]) -> None:
    template = yaml.load(TEMPLATE.read_text(encoding="utf-8"), Loader=_CfnLoader)  # noqa: S506
    env_blocks = [template["Globals"]["Function"]["Environment"]["Variables"]]
    env_blocks += [resources[f]["Properties"].get("Environment", {}).get("Variables", {}) for f in FUNCTIONS]
    for env in env_blocks:
        for key in env:
            assert not any(word in key.upper() for word in ("SECRET_VALUE", "TOKEN", "PASSWORD", "KEY")), key


def test_worker_uses_partial_batch_responses_and_queue_has_redrive(resources: dict[str, Any]) -> None:
    event = resources["WorkerFunction"]["Properties"]["Events"]["Orders"]["Properties"]
    assert event["FunctionResponseTypes"] == ["ReportBatchItemFailures"]
    queue = resources["OrderQueue"]["Properties"]
    assert queue["RedrivePolicy"]["deadLetterTargetArn"] == {"GetAtt": "OrderDeadLetterQueue.Arn"}
    worker_timeout = resources["WorkerFunction"]["Properties"]["Timeout"]
    assert queue["VisibilityTimeout"] >= 6 * worker_timeout


def test_tables_are_on_demand(resources: dict[str, Any]) -> None:
    for name in ("IdempotencyTable", "SyncStateTable"):
        assert resources[name]["Properties"]["BillingMode"] == "PAY_PER_REQUEST"
