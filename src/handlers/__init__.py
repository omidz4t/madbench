"""CLI command handler registration."""

from __future__ import annotations

import argparse

from src.handlers.bench import handle_bench, register_bench_commands
from src.handlers.deploy import (
    handle_build_relay_ping,
    handle_deploy,
    handle_uninstall,
    handle_update_madmail,
    register_deploy_commands,
)
from src.handlers.infra import (
    handle_dns,
    handle_init,
    handle_provision,
    handle_remove,
    handle_status,
    handle_teardown,
    handle_vlan,
    register_infra_commands,
)
from src.handlers.report import (
    handle_report_compare,
    handle_report_generate,
    register_report_commands,
)
from src.handlers.scenario import (
    handle_scenario_describe,
    handle_scenario_list,
    handle_scenario_preflight,
    handle_scenario_run,
    handle_scenario_start,
    handle_scenario_suite,
    register_scenario_commands,
)
from src.handlers.ssh import handle_ssh, register_ssh_commands
from src.handlers.telemetry import (
    handle_telemetry_pull,
    handle_telemetry_start,
    handle_telemetry_stop,
    register_telemetry_commands,
)


def register_all_handlers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    register_infra_commands(subparsers)
    register_ssh_commands(subparsers)
    register_deploy_commands(subparsers)
    register_bench_commands(subparsers)
    register_scenario_commands(subparsers)
    register_telemetry_commands(subparsers)
    register_report_commands(subparsers)


__all__ = [
    "handle_bench",
    "handle_build_relay_ping",
    "handle_deploy",
    "handle_dns",
    "handle_init",
    "handle_provision",
    "handle_remove",
    "handle_report_compare",
    "handle_report_generate",
    "handle_scenario_describe",
    "handle_scenario_list",
    "handle_scenario_preflight",
    "handle_scenario_run",
    "handle_scenario_start",
    "handle_scenario_suite",
    "handle_ssh",
    "handle_status",
    "handle_teardown",
    "handle_telemetry_pull",
    "handle_telemetry_start",
    "handle_telemetry_stop",
    "handle_uninstall",
    "handle_update_madmail",
    "handle_vlan",
    "register_all_handlers",
]
