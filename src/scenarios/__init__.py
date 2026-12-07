"""Benchmark scenario registry."""

from __future__ import annotations

from src.scenarios.base import (
    Scenario,
    ScenarioContext,
    ScenarioResult,
    format_metrics_ascii,
    run_sequential_scenarios,
)
from src.scenarios.classic_scenarios import (
    FanInRetrieveScenario,
    MaxThroughputScenario,
    ProvisionBenchScenario,
    SingleSenderBurstScenario,
    Stress10wScenario,
    Stress30wScenario,
)
from src.scenarios.concurrent_chat import ConcurrentChatScenario
from src.scenarios.core_scenarios import (
    IdleScaleScenario,
    RampLoadScenario,
    RealisticChatScenario,
    SoakScenario,
    parse_duration_seconds,
    parse_int_list,
)
from src.scenarios.group_scenarios import (
    GroupChatScenario,
    GroupFederatedScenario,
    GroupMediaStormScenario,
    GroupRcptLimitScenario,
    GroupReplyCascadeScenario,
    LargeFileTransferScenario,
    LargeGroupChatScenario,
)
from src.scenarios.ping import PingScenario

SCENARIOS: dict[str, type[Scenario]] = {
    ProvisionBenchScenario.name: ProvisionBenchScenario,
    PingScenario.name: PingScenario,
    ConcurrentChatScenario.name: ConcurrentChatScenario,
    Stress10wScenario.name: Stress10wScenario,
    Stress30wScenario.name: Stress30wScenario,
    MaxThroughputScenario.name: MaxThroughputScenario,
    SingleSenderBurstScenario.name: SingleSenderBurstScenario,
    FanInRetrieveScenario.name: FanInRetrieveScenario,
    IdleScaleScenario.name: IdleScaleScenario,
    RealisticChatScenario.name: RealisticChatScenario,
    RampLoadScenario.name: RampLoadScenario,
    SoakScenario.name: SoakScenario,
    GroupChatScenario.name: GroupChatScenario,
    GroupMediaStormScenario.name: GroupMediaStormScenario,
    GroupReplyCascadeScenario.name: GroupReplyCascadeScenario,
    GroupFederatedScenario.name: GroupFederatedScenario,
    GroupRcptLimitScenario.name: GroupRcptLimitScenario,
    LargeGroupChatScenario.name: LargeGroupChatScenario,
    LargeFileTransferScenario.name: LargeFileTransferScenario,
}


def get_scenario(name: str) -> Scenario:
    cls = SCENARIOS.get(name)
    if cls is None:
        valid = ", ".join(sorted(SCENARIOS))
        raise KeyError(f"Unknown scenario '{name}'. Available scenarios: {valid}")
    return cls()


def list_scenarios() -> list[tuple[str, str]]:
    return [(name, cls.description) for name, cls in sorted(SCENARIOS.items())]


__all__ = [
    "ConcurrentChatScenario",
    "GroupChatScenario",
    "GroupFederatedScenario",
    "GroupMediaStormScenario",
    "GroupRcptLimitScenario",
    "GroupReplyCascadeScenario",
    "LargeFileTransferScenario",
    "LargeGroupChatScenario",
    "IdleScaleScenario",
    "PingScenario",
    "RampLoadScenario",
    "RealisticChatScenario",
    "SCENARIOS",
    "Scenario",
    "ScenarioContext",
    "ScenarioResult",
    "SoakScenario",
    "format_metrics_ascii",
    "get_scenario",
    "list_scenarios",
    "parse_duration_seconds",
    "parse_int_list",
    "run_sequential_scenarios",
]
