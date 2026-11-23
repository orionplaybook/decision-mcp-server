"""Live smoke test against the installed service and the real decision model.

  DECISION_LIVE=1 .venv/bin/python -m pytest -m live -v

Uses the `decide` client config (url and token). Skipped unless DECISION_LIVE=1."""

import os

import pytest

from decisionserver.cli import client_config_path
from decisionserver.ctl import SELFTEST_CRITERIA, SELFTEST_STATE, top_choice
from decisionserver.mcpclient import Endpoint, call_tool, read_client_config

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(os.environ.get("DECISION_LIVE") != "1", reason="set DECISION_LIVE=1")]


@pytest.fixture
def live_endpoint():
    import argparse
    conf = read_client_config(client_config_path(argparse.Namespace(client_config=None, config=None)))
    if not conf.get("token"):
        pytest.skip("no client config: decidectl tokens add cli --save-client")
    return Endpoint(url=conf["url"], token=conf["token"])


def test_french_double_charge_routes_to_billing(live_endpoint):
    r = call_tool(live_endpoint, "decide_choice", {
        "state": SELFTEST_STATE, "instructions": "Route this customer message to the team that should handle it.",
        "criteria": SELFTEST_CRITERIA, "id": "route"}, timeout=300)
    label, p = top_choice(r["response"], "route")
    print(f"\n{label} {p} in {r['latency_ms']} ms; response: {r['response']}")
    assert label == "billing" and p > 0.9
