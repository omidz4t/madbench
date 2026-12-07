"""Server deployers for Madmail, Chatmail Relay, and Cloud VLAN networking."""

from src.deployer.chatmail import (
    ChatmailDeployConfig,
    ChatmailDeployResult,
    build_ini_updates as build_chatmail_ini_updates,
    build_install_script as build_chatmail_install_script,
    deploy_chatmail,
)
from src.deployer.madmail import (
    MadmailDeployConfig,
    MadmailDeployResult,
    MadmailUpdateResult,
    build_install_script as build_madmail_install_script,
    build_update_binary_script as build_madmail_update_script,
    deploy_madmail,
    update_madmail_binary,
)
from src.deployer.relay_ping import (
    DEFAULT_RELAY_PING_OUT,
    DEFAULT_RELAY_PING_SRC,
    RelayPingBuildResult,
    build_relay_ping,
    deploy_relay_ping,
)
from src.deployer.vlan import (
    build_sender_vlan_script,
    build_target_vlan_script,
    configure_sender_vlan,
    configure_target_vlan,
)

__all__ = [
    "ChatmailDeployConfig",
    "ChatmailDeployResult",
    "DEFAULT_RELAY_PING_OUT",
    "DEFAULT_RELAY_PING_SRC",
    "MadmailDeployConfig",
    "MadmailDeployResult",
    "MadmailUpdateResult",
    "RelayPingBuildResult",
    "MadmailUpdateResult",
    "RelayPingBuildResult",
    "build_chatmail_ini_updates",
    "build_chatmail_install_script",
    "build_madmail_install_script",
    "build_madmail_update_script",
    "build_relay_ping",
    "build_madmail_update_script",
    "build_relay_ping",
    "build_sender_vlan_script",
    "build_target_vlan_script",
    "configure_sender_vlan",
    "configure_target_vlan",
    "deploy_chatmail",
    "deploy_madmail",
    "deploy_relay_ping",
    "update_madmail_binary",
    "update_madmail_binary",
]
