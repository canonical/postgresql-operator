#!/usr/bin/env -S LD_LIBRARY_PATH=lib python3
# Copyright 2021 Canonical Ltd.
# See LICENSE file for licensing details.

"""Charmed Machine Operator for the PostgreSQL database."""

import json
import logging
import os
import platform
import re
import subprocess
import sys
import time
from datetime import datetime
from functools import cached_property
from hashlib import shake_128
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import urlparse

import psycopg2
import psycopg2.errors
from charmlibs import snap
from charms.data_platform_libs.v0.data_interfaces import DataPeerData, DataPeerUnitData
from charms.data_platform_libs.v0.data_models import TypedCharmBase
from charms.grafana_agent.v0.cos_agent import COSAgentProvider, ProtocolNotFoundError
from charms.postgresql_k8s.v0.postgresql import (
    ACCESS_GROUP_IDENTITY,
    ACCESS_GROUPS,
    REQUIRED_PLUGINS,
    PostgreSQL,
    PostgreSQLCreateUserError,
    PostgreSQLEnableDisableExtensionError,
    PostgreSQLGetCurrentTimelineError,
    PostgreSQLListUsersError,
    PostgreSQLUpdateUserPasswordError,
)
from charms.postgresql_k8s.v0.postgresql_tls import PostgreSQLTLS
from charms.rolling_ops.v0.rollingops import RollingOpsManager, RunWithLock
from ops import JujuVersion, main
from ops.charm import (
    ActionEvent,
    HookEvent,
    InstallEvent,
    LeaderElectedEvent,
    RelationDepartedEvent,
    SecretRemoveEvent,
    StartEvent,
)
from ops.model import (
    ActiveStatus,
    BlockedStatus,
    MaintenanceStatus,
    ModelError,
    Relation,
    RelationDataContent,
    StatusBase,
    Unit,
    WaitingStatus,
)
from ops_tracing import Tracing, set_destination
from tenacity import RetryError, Retrying, retry, stop_after_attempt, stop_after_delay, wait_fixed

from backups import CANNOT_RESTORE_PITR, S3_BLOCK_MESSAGES, PostgreSQLBackups
from cluster import (
    NotReadyError,
    Patroni,
    RemoveRaftMemberFailedError,
    SwitchoverFailedError,
    SwitchoverNotSyncError,
)
from cluster_topology_observer import (
    ClusterTopologyChangeCharmEvents,
    ClusterTopologyObserver,
)
from config import CharmConfig
from constants import (
    APP_SCOPE,
    BACKUP_USER,
    DATABASE_DEFAULT_NAME,
    DATABASE_PORT,
    METRICS_PORT,
    MONITORING_PASSWORD_KEY,
    MONITORING_SNAP_SERVICE,
    MONITORING_USER,
    PATRONI_CONF_PATH,
    PATRONI_PASSWORD_KEY,
    PEER,
    PGBACKREST_METRICS_PORT,
    PGBACKREST_MONITORING_SNAP_SERVICE,
    PLUGIN_OVERRIDES,
    POSTGRESQL_SNAP_NAME,
    RAFT_PASSWORD_KEY,
    RAFT_PORT,
    REPLICATION_PASSWORD_KEY,
    REPLICATION_USER,
    REWIND_PASSWORD_KEY,
    REWIND_USER,
    SECRET_DELETED_LABEL,
    SECRET_INTERNAL_LABEL,
    SECRET_KEY_OVERRIDES,
    SNAP_PACKAGES,
    SPI_MODULE,
    SYSTEM_USERS,
    TLS_CA_FILE,
    TLS_CERT_FILE,
    TLS_KEY_FILE,
    TRACING_PROTOCOL,
    TRACING_RELATION_NAME,
    UNIT_SCOPE,
    UPDATE_CERTS_BIN_PATH,
    USER,
    USER_PASSWORD_KEY,
)
from ldap import PostgreSQLLDAP
from relations.async_replication import (
    REPLICATION_CONSUMER_RELATION,
    REPLICATION_OFFER_RELATION,
    PostgreSQLAsyncReplication,
)
from relations.db import EXTENSIONS_BLOCKING_MESSAGE, DbProvides
from relations.postgresql_provider import PostgreSQLProvider
from relations.tls_transfer import TLSTransfer
from rotate_logs import RotateLogs
from upgrade import PostgreSQLUpgrade, get_postgresql_dependencies_model
from utils import new_password, snap_refreshed

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)
logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)

PRIMARY_NOT_REACHABLE_MESSAGE = "waiting for primary to be reachable from this unit"
EXTENSIONS_DEPENDENCY_MESSAGE = "Unsatisfied plugin dependencies. Please check the logs"
EXTENSION_OBJECT_MESSAGE = "Cannot disable plugins: Existing objects depend on it. See logs"

Scopes = Literal["app", "unit"]
PASSWORD_USERS = [*SYSTEM_USERS, "patroni"]


class CannotConnectError(Exception):
    """Cannot run smoke check on connected Database."""


class StorageUnavailableError(Exception):
    """Cannot find storage mountpoint."""


def charm_tracing_config(endpoint_requirer: COSAgentProvider) -> None:
    """Utility function to set tracing destination."""
    if not endpoint_requirer.is_ready():
        return

    try:
        if not (endpoint := endpoint_requirer.get_tracing_endpoint(TRACING_PROTOCOL)):
            return
    except ProtocolNotFoundError:
        logger.warning(
            "Endpoint for tracing wasn't provided as tracing backend isn't ready yet. If grafana-agent isn't connected to a tracing backend, integrate it. Otherwise this issue should resolve itself in a few events."
        )
        return

    endpoint = f"{endpoint}/v1/traces"

    if endpoint.startswith("https://"):
        # if endpoint is https BUT we don't have a server_cert yet:
        # disable charm tracing until we do to prevent tls errors
        logger.warning("Cannot send traces to an https endpoint without a certificate.")
        return
    set_destination(endpoint, None)


class PostgresqlOperatorCharm(TypedCharmBase[CharmConfig]):
    """Charmed Operator for the PostgreSQL database."""

    config_type = CharmConfig
    on = ClusterTopologyChangeCharmEvents()

    def __init__(self, *args):
        super().__init__(*args)

        # Support for disabling the operator.
        disable_file = Path(f"{os.environ.get('CHARM_DIR')}/disable")
        if disable_file.exists():
            logger.warning(
                f"\n\tDisable file `{disable_file.resolve()}` found, the charm will skip all events."
                "\n\tTo resume normal operations, please remove the file."
            )
            self.unit.status = BlockedStatus("Disabled")
            sys.exit(0)

        self.peer_relation_app = DataPeerData(
            self.model,
            relation_name=PEER,
            secret_field_name=SECRET_INTERNAL_LABEL,
            deleted_label=SECRET_DELETED_LABEL,
        )
        self.peer_relation_unit = DataPeerUnitData(
            self.model,
            relation_name=PEER,
            secret_field_name=SECRET_INTERNAL_LABEL,
            deleted_label=SECRET_DELETED_LABEL,
        )

        run_cmd = (
            "/usr/bin/juju-exec" if self.model.juju_version.major > 2 else "/usr/bin/juju-run"
        )
        self._observer = ClusterTopologyObserver(self, run_cmd)
        self._rotate_logs = RotateLogs(self)
        self.framework.observe(self.on.cluster_topology_change, self._on_cluster_topology_change)
        self.framework.observe(self.on.databases_change, self._on_databases_change)
        self.framework.observe(self.on.install, self._on_install)
        self.framework.observe(self.on.leader_elected, self._on_leader_elected)
        self.framework.observe(self.on.config_changed, self._on_config_changed)
        self.framework.observe(self.on.get_primary_action, self._on_get_primary)
        self.framework.observe(self.on[PEER].relation_changed, self._on_peer_relation_changed)
        self.framework.observe(self.on.secret_changed, self._on_peer_relation_changed)
        self.framework.observe(self.on[PEER].relation_departed, self._on_peer_relation_departed)
        self.framework.observe(self.on.start, self._on_start)
        self.framework.observe(self.on.get_password_action, self._on_get_password)
        self.framework.observe(self.on.set_password_action, self._on_set_password)
        self.framework.observe(self.on.promote_to_primary_action, self._on_promote_to_primary)
        self.framework.observe(self.on.update_status, self._on_update_status)
        self.framework.observe(self.on.secret_remove, self._on_secret_remove)
        self.framework.observe(self.on.remove, self._on_remove)
        self.cluster_name = self.app.name
        self._member_name = self.unit.name.replace("/", "-")

        self._certs_path = "/usr/local/share/ca-certificates"
        self._storage_path = self.meta.storages["pgdata"].location

        self.upgrade = PostgreSQLUpgrade(
            self,
            model=get_postgresql_dependencies_model(),
            relation_name="upgrade",
            substrate="vm",
        )
        self.postgresql_client_relation = PostgreSQLProvider(self)
        self.legacy_db_relation = DbProvides(self, admin=False)
        self.legacy_db_admin_relation = DbProvides(self, admin=True)
        self.backup = PostgreSQLBackups(self, "s3-parameters")
        self.ldap = PostgreSQLLDAP(self, "ldap")
        self.tls = PostgreSQLTLS(self, PEER)
        self.tls_transfer = TLSTransfer(self, PEER)
        self.async_replication = PostgreSQLAsyncReplication(self)
        self.restart_manager = RollingOpsManager(
            charm=self, relation="restart", callback=self._restart
        )
        self._observer.start_observer()
        self._rotate_logs.start_log_rotation()
        self._grafana_agent = COSAgentProvider(
            self,
            metrics_endpoints=[
                {"path": "/metrics", "port": METRICS_PORT},
                {"path": "/metrics", "port": PGBACKREST_METRICS_PORT},
            ],
            scrape_configs=self.patroni_scrape_config,
            refresh_events=[
                self.on[PEER].relation_changed,
                self.on.secret_changed,
                self.on.secret_remove,
            ],
            log_slots=[f"{POSTGRESQL_SNAP_NAME}:logs"],
            tracing_protocols=[TRACING_PROTOCOL],
        )
        self.tracing = Tracing(self, tracing_relation_name=TRACING_RELATION_NAME)
        charm_tracing_config(self._grafana_agent)

    def _on_databases_change(self, _):
        """Handle databases change event."""
        self.update_config()
        logger.debug("databases changed")
        timestamp = datetime.now()
        self.unit_peer_data.update({"pg_hba_needs_update_timestamp": str(timestamp)})
        logger.debug(f"authorisation rules changed at {timestamp}")

    def patroni_scrape_config(self) -> list[dict]:
        """Generates scrape config for the Patroni metrics endpoint."""
        return [
            {
                "metrics_path": "/metrics",
                "static_configs": [{"targets": [f"{self._unit_ip}:8008"]}],
                "tls_config": {"insecure_skip_verify": True},
                "scheme": "https" if self.is_tls_enabled else "http",
            }
        ]

    @property
    def app_units(self) -> set[Unit]:
        """The peer-related units in the application."""
        if not self._peers:
            return set()

        return {self.unit, *self._peers.units}

    def scoped_peer_data(self, scope: Scopes) -> RelationDataContent | dict[str, str] | None:
        """Returns peer data based on scope."""
        if scope == APP_SCOPE:
            return self.app_peer_data
        elif scope == UNIT_SCOPE:
            return self.unit_peer_data

    @property
    def app_peer_data(self) -> dict:
        """Application peer relation data object."""
        return self.all_peer_data.get(self.app, {})

    @property
    def unit_peer_data(self) -> dict:
        """Unit peer relation data object."""
        return self.all_peer_data.get(self.unit, {})

    @property
    def all_peer_data(self) -> dict:
        """Return all peer data if available."""
        if self._peers is None:
            return {}

        # RelationData has dict like API
        return self._peers.data  # type: ignore

    def _peer_data(self, scope: Scopes) -> RelationDataContent | dict[str, str]:
        """Return corresponding databag for app/unit."""
        relation = self.model.get_relation(PEER)
        if relation is None:
            return {}

        return relation.data[self._scope_obj(scope)]

    def _scope_obj(self, scope: Scopes):
        if scope == APP_SCOPE:
            return self.app
        if scope == UNIT_SCOPE:
            return self.unit

    def peer_relation_data(self, scope: Scopes) -> DataPeerData:
        """Returns the peer relation data per scope."""
        if scope == APP_SCOPE:
            return self.peer_relation_app
        elif scope == UNIT_SCOPE:
            return self.peer_relation_unit
        raise ValueError(f"Unknown scope: {scope}")

    def _translate_field_to_secret_key(self, key: str) -> str:
        """Change 'key' to secrets-compatible key field."""
        if not self.model.juju_version.has_secrets:
            return key
        key = SECRET_KEY_OVERRIDES.get(key, key)
        new_key = key.replace("_", "-")
        return new_key.strip("-")

    def get_secret(self, scope: Scopes, key: str) -> str | None:
        """Get secret from the secret storage."""
        if scope not in get_args(Scopes):
            raise RuntimeError("Unknown secret scope.")

        if not (peers := self.model.get_relation(PEER)):
            return None
        secret_key = self._translate_field_to_secret_key(key)
        # Old translation in databag is to be taken
        if result := self.peer_relation_data(scope).fetch_my_relation_field(peers.id, key):
            return result

        return self.peer_relation_data(scope).get_secret(peers.id, secret_key)

    def set_secret(self, scope: Scopes, key: str, value: str | None) -> str | None:
        """Set secret from the secret storage."""
        if scope not in get_args(Scopes):
            raise RuntimeError("Unknown secret scope.")

        if not value:
            return self.remove_secret(scope, key)

        if not (peers := self.model.get_relation(PEER)):
            return None
        secret_key = self._translate_field_to_secret_key(key)
        # Old translation in databag is to be deleted
        (self.scoped_peer_data(scope) or {}).pop(key, None)
        self.peer_relation_data(scope).set_secret(peers.id, secret_key, value)

    def remove_secret(self, scope: Scopes, key: str) -> None:
        """Removing a secret."""
        if scope not in get_args(Scopes):
            raise RuntimeError("Unknown secret scope.")

        if not (peers := self.model.get_relation(PEER)):
            return None
        secret_key = self._translate_field_to_secret_key(key)

        self.peer_relation_data(scope).delete_relation_data(peers.id, [secret_key])

    @property
    def is_cluster_initialised(self) -> bool:
        """Returns whether the cluster is already initialised."""
        return "cluster_initialised" in self.app_peer_data

    @property
    def is_cluster_restoring_backup(self) -> bool:
        """Returns whether the cluster is restoring a backup."""
        return "restoring-backup" in self.app_peer_data

    @property
    def is_cluster_restoring_to_time(self) -> bool:
        """Returns whether the cluster is restoring a backup to a specific time."""
        return "restore-to-time" in self.app_peer_data

    @property
    def is_unit_departing(self) -> bool:
        """Returns whether the unit is departing."""
        return "departing" in self.unit_peer_data

    @property
    def is_unit_stopped(self) -> bool:
        """Returns whether the unit is stopped."""
        return "stopped" in self.unit_peer_data

    @cached_property
    def postgresql(self) -> PostgreSQL:
        """Returns an instance of the object used to interact with the database."""
        # TODO: Port none handling in the lib
        return PostgreSQL(
            primary_host=self.primary_endpoint,  # type: ignore
            # Connecting to local Postgresql socket
            current_host="/tmp/snap-private-tmp/snap.charmed-postgresql/tmp/",  # noqa: S108
            user=USER,
            password=self.get_secret(APP_SCOPE, f"{USER}-password"),  # type: ignore
            database=DATABASE_DEFAULT_NAME,
            system_users=SYSTEM_USERS,
        )

    @cached_property
    def primary_endpoint(self) -> str | None:
        """Returns the endpoint of the primary instance or None when no primary available."""
        if not self._peers:
            logger.debug("primary endpoint early exit: Peer relation not joined yet.")
            return None
        try:
            primary = self._patroni.get_primary() or self._patroni.get_standby_leader()
            primary_endpoint = self._patroni.get_member_ip(primary) if primary else None
            # Force a retry if there is no primary or the member that was
            # returned is not in the list of the current cluster members
            # (like when the cluster was not updated yet after a failed switchover).
            if not primary_endpoint:
                logger.warning(f"Missing primary IP for {primary}")
                primary_endpoint = None
            elif primary_endpoint not in self._units_ips:
                if len(self._peers.units) == 0:
                    logger.info(f"The unit didn't join {PEER} relation? Using {primary_endpoint}")
                elif len(self._units_ips) == 1 and len(self._peers.units) > 1:
                    logger.warning(f"Possibly incomplete peer data, keep using {primary_endpoint}")
                else:
                    logger.debug("Early exit primary_endpoint: Primary IP not in cached peer list")
                    primary_endpoint = None
        except RetryError:
            return None
        else:
            return primary_endpoint

    def get_hostname_by_unit(self, _) -> str:
        """Create a DNS name for a PostgreSQL unit.

        Returns:
            A string representing the hostname of the PostgreSQL unit.
        """
        # For now, as there is no DNS hostnames on VMs, and it would also depend on
        # the underlying provider (LXD, MAAS, etc.), the unit IP is returned.
        return self._unit_ip

    def _on_secret_remove(self, event: SecretRemoveEvent) -> None:
        if self.model.juju_version < JujuVersion("3.6.11"):
            logger.warning(
                "Skipping secret revision removal due to https://github.com/juju/juju/issues/20782"
            )
            return

        # A secret removal (entire removal, not just a revision removal) causes
        # https://github.com/juju/juju/issues/20794. This check is to avoid the
        # errors that would happen if we tried to remove the revision in that case
        # (in the revision removal, the label is present).
        if event.secret.label is None:
            logger.debug("Secret with no label cannot be removed")
            return

        logger.debug(f"Removing secret with label {event.secret.label} revision {event.revision}")
        event.remove_revision()

    def _on_get_primary(self, event: ActionEvent) -> None:
        """Get primary instance."""
        try:
            primary = self._patroni.get_primary(unit_name_pattern=True)
            event.set_results({"primary": primary})
        except RetryError as e:
            logger.error(f"failed to get primary with error {e}")

    def updated_synchronous_node_count(self) -> bool:
        """Tries to update synchronous_node_count configuration and reports the result."""
        try:
            self._patroni.update_synchronous_node_count()
            return True
        except RetryError:
            logger.debug("Unable to set synchronous_node_count")
            return False

    def _on_peer_relation_departed_early_exit(self, event: RelationDepartedEvent) -> bool:
        if not event.departing_unit:
            logger.debug("Early exit on_peer_relation_departed: No departing unit")
            return True
        if event.departing_unit == self.unit:
            logger.debug("Early exit on_peer_relation_departed: Skipping departing unit")
            return True

        if self.has_raft_keys():
            logger.debug("Early exit on_peer_relation_departed: Raft recovery in progress")
            return True
        return False

    def _on_peer_relation_departed(self, event: RelationDepartedEvent) -> None:
        """The leader removes the departing units from the list of cluster members."""
        # Don't handle this event in the same unit that is departing.
        if self._on_peer_relation_departed_early_exit(event):
            return

        # Remove the departing member from the raft cluster.
        try:
            departing_member = event.departing_unit.name.replace("/", "-")  # type: ignore
            if member_ip := self._patroni.get_member_ip(departing_member):
                self._patroni.remove_raft_member(f"{member_ip}:{RAFT_PORT}")
        except RemoveRaftMemberFailedError:
            logger.debug(
                "Deferring on_peer_relation_departed: Failed to remove member from raft cluster"
            )
            event.defer()
            return
        except RetryError:
            logger.warning(
                f"Early exit on_peer_relation_departed: Cannot get {event.departing_unit} member IP"
            )
            return

        # Allow leader to update the cluster members.
        if not self.unit.is_leader():
            return

        if not self.is_cluster_initialised or not self.updated_synchronous_node_count():
            logger.debug("Deferring on_peer_relation_departed: cluster not initialized")
            event.defer()
            return

        # Remove cluster members one at a time.
        for member_ip in self._get_ips_to_remove():
            # Check that all members are ready before removing unit from the cluster.
            if not self._patroni.are_all_members_ready():
                logger.info("Deferring reconfigure: another member doing sync right now")
                event.defer()
                return

            # Update the list of the current members.
            self._remove_from_members_ips(member_ip)
            self.update_config()

            if self.primary_endpoint:
                self._update_relation_endpoints()
            else:
                self.unit.status = WaitingStatus(PRIMARY_NOT_REACHABLE_MESSAGE)
                return

        # Update the sync-standby endpoint in the async replication data.
        self.async_replication.update_async_replication_data()

    def _stuck_raft_cluster_check(self) -> None:
        """Check for stuck raft cluster and reinitialise if safe."""
        raft_stuck = False
        all_units_stuck = True
        candidate = self.app_peer_data.get("raft_selected_candidate")
        for key, data in self.all_peer_data.items():
            if key == self.app:
                continue
            if "raft_stuck" in data:
                raft_stuck = True
            else:
                all_units_stuck = False
            if not candidate and "raft_candidate" in data:
                candidate = key

        if not raft_stuck:
            return

        if not all_units_stuck:
            logger.warning("Stuck raft not yet detected on all units")
            return

        if not candidate:
            logger.warning("Stuck raft has no candidate")
            return
        if "raft_selected_candidate" not in self.app_peer_data:
            logger.info(f"{candidate.name} selected for new raft leader")
            self.app_peer_data["raft_selected_candidate"] = candidate.name

    def _stuck_raft_cluster_rejoin(self) -> None:
        """Reconnect cluster to new raft."""
        primary = None
        for key, data in self.all_peer_data.items():
            if key == self.app:
                continue
            if "raft_primary" in data:
                primary = key
                break

        if primary and "raft_reset_primary" not in self.app_peer_data:
            logger.info("Updating the primary endpoint")
            self.app_peer_data.pop("members_ips", None)
            if self._peers:
                for unit in self._peers.units:
                    if ip := self._get_unit_ip(unit):
                        self._add_to_members_ips(ip)
            if self._unit_ip:
                self._add_to_members_ips(self._unit_ip)
            self.app_peer_data["raft_reset_primary"] = "True"
            self._update_relation_endpoints()
        if (
            "raft_rejoin" not in self.app_peer_data
            and "raft_followers_stopped" in self.app_peer_data
            and "raft_reset_primary" in self.app_peer_data
        ):
            logger.info("Notify units they can rejoin")
            self.app_peer_data["raft_rejoin"] = "True"

    def _stuck_raft_cluster_stopped_check(self) -> None:
        """Check that the cluster is stopped."""
        if not self._peers or "raft_followers_stopped" in self.app_peer_data:
            return

        for key, data in self._peers.data.items():
            if key == self.app:
                continue
            if "raft_stopped" not in data:
                return

        logger.info("Cluster is shut down")
        self.app_peer_data["raft_followers_stopped"] = "True"

    def _stuck_raft_cluster_cleanup(self) -> None:
        if self._peers:
            for key, data in self._peers.data.items():
                if key == self.app:
                    continue
                for flag in data:
                    if flag.startswith("raft_"):
                        return

            logger.info("Cleaning up raft app data")
            self.app_peer_data.pop("raft_rejoin", None)
            self.app_peer_data.pop("raft_reset_primary", None)
            self.app_peer_data.pop("raft_selected_candidate", None)
            self.app_peer_data.pop("raft_followers_stopped", None)

    def _raft_reinitialisation(self) -> None:
        """Handle raft cluster loss of quorum."""
        # Skip to cleanup if rejoining
        if "raft_rejoin" not in self.app_peer_data:
            if self.unit.is_leader():
                self._stuck_raft_cluster_check()

            if (
                candidate := self.app_peer_data.get("raft_selected_candidate")
            ) and "raft_stopped" not in self.unit_peer_data:
                self.unit_peer_data.pop("raft_stuck", None)
                self.unit_peer_data.pop("raft_candidate", None)
                self._patroni.remove_raft_data()
                logger.info(f"Stopping {self.unit.name}")
                self.unit_peer_data["raft_stopped"] = "True"

            if self.unit.is_leader():
                self._stuck_raft_cluster_stopped_check()

            if (
                candidate == self.unit.name
                and "raft_primary" not in self.unit_peer_data
                and "raft_followers_stopped" in self.app_peer_data
            ):
                self.unit.status = MaintenanceStatus("Reinitialising raft")
                logger.info(f"Reinitialising {self.unit.name} as primary")
                self._patroni.reinitialise_raft_data()
                self.unit_peer_data["raft_primary"] = "True"

            if self.unit.is_leader():
                self._stuck_raft_cluster_rejoin()

        if "raft_rejoin" in self.app_peer_data:
            logger.info("Cleaning up raft unit data")
            self.unit_peer_data.pop("raft_primary", None)
            self.unit_peer_data.pop("raft_stopped", None)
            self.update_config()
            self._patroni.start_patroni()
            self._set_primary_status_message()

            if self.unit.is_leader():
                self._stuck_raft_cluster_cleanup()

    def has_raft_keys(self):
        """Checks for the presence of raft recovery keys in peer data."""
        for key in self.app_peer_data:
            if key.startswith("raft_"):
                return True

        return any(key.startswith("raft_") for key in self.unit_peer_data)

    def _peer_relation_changed_checks(self, event: HookEvent) -> bool:
        """Split of to reduce complexity."""
        # Prevents the cluster to be reconfigured before it's bootstrapped in the leader.
        if not self.is_cluster_initialised:
            logger.debug("Deferring on_peer_relation_changed: cluster not initialized")
            event.defer()
            return False

        if not self.upgrade.idle:
            logger.debug("Defer on_peer_relation_changed: upgrade in progress")
            event.defer()
            return False

        # Check whether raft is stuck.
        if self.has_raft_keys():
            self._raft_reinitialisation()
            logger.debug("Early exit on_peer_relation_changed: stuck raft recovery")
            return False

        # If the unit is the leader, it can reconfigure the cluster.
        if self.unit.is_leader() and not self._reconfigure_cluster(event):
            event.defer()
            return False

        if self._update_member_ip():
            return False

        # Don't update this member before it's part of the members list.
        if self._unit_ip not in self.members_ips:
            logger.debug("Early exit on_peer_relation_changed: Unit not in the members list")
            return False
        return True

    def _on_peer_relation_changed(self, event: HookEvent):
        """Reconfigure cluster members when something changes."""
        if not self._peer_relation_changed_checks(event):
            return

        # Update the list of the cluster members in the replicas to make them know each other.
        try:
            # Update the members of the cluster in the Patroni configuration on this unit.
            self.update_config()
        except RetryError:
            self.unit.status = MaintenanceStatus("cluster member update failed, retrying")
            return
        except ValueError as e:
            self.unit.status = BlockedStatus("Configuration Error. Please check the logs")
            logger.error("Invalid configuration: %s", str(e))
            return

        # Update the async replication data with the current unit IP.
        self.async_replication.update_async_replication_data()

        # Should not override a blocked status
        if isinstance(self.unit.status, BlockedStatus):
            logger.debug("on_peer_relation_changed early exit: Unit in blocked status")
            return

        if (
            self.is_cluster_restoring_backup or self.is_cluster_restoring_to_time
        ) and not self._was_restore_successful():
            logger.debug("on_peer_relation_changed early exit: Backup restore check failed")
            return

        # Start can be called here multiple times as it's idempotent.
        # At this moment, it starts Patroni at the first time the data is received
        # in the relation.
        self._patroni.start_patroni()

        # Assert the member is up and running before marking the unit as active.
        if not self._patroni.member_started:
            logger.debug("Deferring on_peer_relation_changed: awaiting for member to start")
            self.unit.status = WaitingStatus("awaiting for member to start")
            event.defer()
            return

        self._start_stop_pgbackrest_service(event)

        # This is intended to be executed only when leader is reinitializing S3 connection due to the leader change.
        if (
            "s3-initialization-start" in self.app_peer_data
            and "s3-initialization-done" not in self.unit_peer_data
            and self.is_primary
            and not self.backup._on_s3_credential_changed_primary(event)
        ):
            return

        # Clean-up unit initialization data after successful sync to the leader.
        if "s3-initialization-done" in self.app_peer_data and not self.unit.is_leader():
            self.unit_peer_data.update({
                "stanza": "",
                "s3-initialization-block-message": "",
                "s3-initialization-done": "",
                "s3-initialization-start": "",
            })

        self._update_new_unit_status()

    # Split off into separate function, because of complexity _on_peer_relation_changed
    def _start_stop_pgbackrest_service(self, event: HookEvent) -> None:
        # Start or stop the pgBackRest TLS server service when TLS certificate change.
        if not self.backup.start_stop_pgbackrest_service():
            logger.debug(
                "Deferring on_peer_relation_changed: awaiting for TLS server service to start on primary"
            )
            event.defer()
            return

        self.backup.coordinate_stanza_fields()

        if "exporter-started" not in self.unit_peer_data:
            self._setup_exporter()
        if "pgbackrest-exporter-started" not in self.unit_peer_data:
            self._setup_pgbackrest_exporter()

    def _update_new_unit_status(self) -> None:
        """Update the status of a new unit that recently joined the cluster."""
        # Only update the connection endpoints if there is a primary.
        # A cluster can have all members as replicas for some time after
        # a failed switchover, so wait until the primary is elected.
        if self.primary_endpoint:
            self._update_relation_endpoints()
            self.async_replication.handle_read_only_mode()
        else:
            self.unit.status = WaitingStatus(PRIMARY_NOT_REACHABLE_MESSAGE)

    def _reconfigure_cluster(self, event: HookEvent) -> bool:
        """Reconfigure the cluster by adding and removing members IPs to it.

        Returns:
            Whether it was possible to reconfigure the cluster.
        """
        # Remove departing units when the leader changes.
        if self.is_cluster_initialised and not self._patroni.cleanup_raft_cluster():
            logger.debug("Deferring on_peer_relation_changed: failed to remove raft member")
            return False
        try:
            self._add_members(event)
        except Exception:
            logger.debug("Deferring on_peer_relation_changed: Unable to add members")
            return False
        return True

    def _update_member_ip(self) -> bool:
        """Update the member IP in the unit databag.

        Returns:
            Whether the IP was updated.
        """
        # Stop Patroni (and update the member IP) if it was previously isolated
        # from the cluster network. Patroni will start back when its IP address is
        # updated in all the units through the peer relation changed event (in that
        # hook, the configuration is updated and the service is started - or only
        # reloaded in the other units).
        stored_ip = self.unit_peer_data.get("ip")
        current_ip = self.get_hostname_by_unit(None)
        if stored_ip is None:
            self.unit_peer_data.update({"ip": current_ip})
            return False
        elif current_ip != stored_ip:
            logger.info(f"ip changed from {stored_ip} to {current_ip}")
            self.unit_peer_data.update({"ip-to-remove": stored_ip})
            self.unit_peer_data.update({"ip": current_ip})
            # Update the async replication data with the new unit IP.
            self.async_replication.update_async_replication_data()
            # Remove the old IP from the Raft cluster while Patroni is still
            # running. When Patroni restarts with the new self_addr, PySyncObj
            # will create fresh journal files for the new IP — the orphaned
            # old-IP files in the raft data_dir are harmless.
            try:
                self._patroni.remove_raft_member(f"{stored_ip}:{RAFT_PORT}")
            except RemoveRaftMemberFailedError:
                logger.warning(
                    "Failed to remove old IP %s from Raft cluster during IP change", stored_ip
                )
            self._patroni.stop_patroni()
            self._update_certificate()
            return True
        else:
            # Only clear ip-to-remove after the leader has processed it
            # (removed the old IP from members_ips). This prevents a race
            # where the leader sees an empty ip-to-remove and skips cleanup.
            ip_to_remove = self.unit_peer_data.get("ip-to-remove")
            if not ip_to_remove or ip_to_remove not in self.members_ips:
                self.unit_peer_data.update({"ip-to-remove": ""})
            return False

    def _add_members(self, event):
        """Add new cluster members.

        This method is responsible for adding new members to the cluster
        when new units are added to the application. This event is deferred if
        one of the current units is copying data from the primary, to avoid
        multiple units copying data at the same time, which can cause slow
        transfer rates in these processes and overload the primary instance.
        """
        try:
            # Compare set of Patroni cluster members and Juju hosts
            # to avoid the unnecessary reconfiguration.
            if (
                self._patroni.cluster_members == self._hosts
                and self._units_ips <= self.members_ips
            ):
                logger.debug("Early exit add_members: Patroni members equal Juju hosts")
                return

            logger.info("Reconfiguring cluster")
            self.unit.status = MaintenanceStatus("reconfiguring cluster")
            for member in self._hosts - self._patroni.cluster_members:
                logger.debug("Adding %s to cluster", member)
                self.add_cluster_member(member)

            if missing_ips := self._units_ips - self.members_ips:
                for ip in missing_ips:
                    logger.info("Adding new IP %s to the members list", ip)
                    self._add_to_members_ips(ip)
                self.update_config()
            self._patroni.update_synchronous_node_count()
        except NotReadyError:
            logger.info("Deferring reconfigure: another member doing sync right now")
            event.defer()
        except RetryError:
            logger.info("Deferring reconfigure: couldn't retrieve current cluster members")
            event.defer()

    def add_cluster_member(self, member: str) -> None:
        """Add member to the cluster if all members are already up and running.

        Raises:
            NotReadyError if either the new member or the current members are not ready.
        """
        unit = self.model.get_unit("/".join(member.rsplit("-", 1)))
        member_ip = self._get_unit_ip(unit)

        if not self._patroni.are_all_members_ready():
            logger.info("not all members are ready")
            raise NotReadyError("not all members are ready")

        # Add the member to the list that should be updated in each other member.
        if member_ip:
            self._add_to_members_ips(member_ip)

        # Update Patroni configuration file.
        try:
            self.update_config()
        except RetryError:
            self.unit.status = MaintenanceStatus("cluster member update failed, retrying")

    def _get_unit_ip(self, unit: Unit) -> str | None:
        """Get the IP address of a specific unit."""
        # Check if host is current host.
        ip = None
        if unit == self.unit:
            ip = self.model.get_binding(PEER).network.bind_address
        # Check if host is a peer.
        elif self._peers is not None and unit in self._peers.data:
            ip = self._peers.data[unit].get("private-address")
        # Return None if the unit is not a peer neither the current unit.
        if ip:
            return str(ip)
        return None

    @property
    def _hosts(self) -> set:
        """List of the current Juju hosts.

        Returns:
            a set containing the current Juju hosts
                with the names using - instead of /
                to match Patroni members names
        """
        peers = self.model.get_relation(PEER)
        hosts = [self.unit.name.replace("/", "-")] + [
            unit.name.replace("/", "-") for unit in (peers.units if peers is not None else [])
        ]
        return set(hosts)

    @cached_property
    def _patroni(self) -> Patroni:
        """Returns an instance of the Patroni object."""
        return Patroni(
            self,
            self._unit_ip,
            self.cluster_name,
            self._member_name,
            self.app.planned_units(),
            self._peer_members_ips,
            self._get_password(),
            self._replication_password,
            self.get_secret(APP_SCOPE, REWIND_PASSWORD_KEY),
            self.get_secret(APP_SCOPE, RAFT_PASSWORD_KEY),
            self.get_secret(APP_SCOPE, PATRONI_PASSWORD_KEY),
        )

    @property
    def is_connectivity_enabled(self) -> bool:
        """Return whether this unit can be connected externally."""
        return self.unit_peer_data.get("connectivity", "on") == "on"

    def reset_stale_connectivity_flag(self) -> None:
        """Reset a stale "connectivity: off" left by an interrupted backup.

        The flag is written to the unit peer databag during replica backups and survives
        restarts/upgrades; without this recovery a unit stuck "off" stays externally
        disconnected (pg_hba rejects peer/replica connections). Skipped while any backup
        is in progress cluster-wide to avoid un-hiding a unit mid-backup.
        """
        if self.unit_peer_data.get("connectivity") != "off":
            return
        if self._patroni.is_creating_backup:
            return
        logger.info("Resetting stale connectivity flag left by an interrupted backup")
        self.unit_peer_data["connectivity"] = "on"
        # Re-render immediately: the flag alone doesn't reopen pg_hba, and callers that
        # don't update the configuration themselves would otherwise leave the unit
        # rejecting connections while the databag claims it is reachable.
        self.update_config()

    @property
    def is_ldap_charm_related(self) -> bool:
        """Return whether this unit has an LDAP charm related."""
        return self.app_peer_data.get("ldap_enabled", "False") == "True"

    @property
    def is_ldap_enabled(self) -> bool:
        """Return whether this unit has LDAP enabled."""
        return self.is_ldap_charm_related and self.is_cluster_initialised

    @property
    def is_primary(self) -> bool:
        """Return whether this unit is the primary instance."""
        return self.unit.name == self._patroni.get_primary(unit_name_pattern=True)

    @property
    def is_standby_leader(self) -> bool:
        """Return whether this unit is the standby leader instance."""
        return self.unit.name == self._patroni.get_standby_leader(unit_name_pattern=True)

    @property
    def is_tls_enabled(self) -> bool:
        """Return whether TLS is enabled."""
        return all(self.tls.get_tls_files())

    @property
    def is_peer_data_tls_set(self) -> bool:
        """Return whether the TLS flag is raised in the peer data."""
        return bool(self.unit_peer_data.get("tls"))

    @property
    def _peer_members_ips(self) -> set[str]:
        """Fetch current list of peer members IPs.

        Returns:
            A list of peer members addresses (strings).
        """
        # Get all members IPs and remove the current unit IP from the list.
        addresses = self.members_ips
        current_unit_ip = self._unit_ip
        if current_unit_ip in addresses:
            addresses.remove(current_unit_ip)
        return addresses

    @property
    def _units_ips(self) -> set[str]:
        """Fetch current list of peers IPs.

        Returns:
            A list of peers addresses (strings).
        """
        # Get all members IPs and remove the current unit IP from the list.
        peer_units = self._peers.units if self._peers is not None else set()
        addresses = {ip for unit in peer_units if (ip := self._get_unit_ip(unit)) is not None}
        addresses.add(self._unit_ip)
        return addresses

    @property
    def members_ips(self) -> set[str]:
        """Returns the list of IPs addresses of the current members of the cluster."""
        if not self._peers:
            return set()
        return set(json.loads(self._peers.data[self.app].get("members_ips", "[]")))

    def _add_to_members_ips(self, ip: str) -> None:
        """Add one IP to the members list."""
        self._update_members_ips(ip_to_add=ip)

    def _remove_from_members_ips(self, ip: str) -> None:
        """Remove IPs from the members list."""
        self._update_members_ips(ip_to_remove=ip)

    def _update_members_ips(
        self, ip_to_add: str | None = None, ip_to_remove: str | None = None
    ) -> None:
        """Update cluster member IPs on application data.

        Member IPs on application data are used to determine when a unit of PostgreSQL
        should be added or removed from the PostgreSQL cluster.

        NOTE: this function does not update the IPs on the PostgreSQL cluster
        in the Patroni configuration.
        """
        # Allow leader to reset which members are part of the cluster.
        if not self.unit.is_leader():
            return

        if self._peers is None:
            return

        ips = json.loads(self._peers.data[self.app].get("members_ips", "[]"))
        if ip_to_add and ip_to_add not in ips:
            ips.append(ip_to_add)
        elif ip_to_remove:
            ips.remove(ip_to_remove)
        self._peers.data[self.app]["members_ips"] = json.dumps(ips)

    @retry(
        stop=stop_after_delay(60),
        wait=wait_fixed(5),
        reraise=True,
    )
    def _change_primary(self) -> None:
        """Change the primary member of the cluster."""
        # Try to switchover to another member and raise an exception if it doesn't succeed.
        # If it doesn't happen on time, Patroni will automatically run a fail-over.
        try:
            # Get the current primary to check if it has changed later.
            current_primary = self._patroni.get_primary()

            # Trigger the switchover.
            self._patroni.switchover()

            # Wait for the switchover to complete.
            if current_primary is None:
                return
            self._patroni.primary_changed(current_primary)

            logger.info("successful switchover")
        except (RetryError, SwitchoverFailedError) as e:
            logger.warning(
                f"switchover failed with reason: {e} - an automatic failover will be triggered"
            )

    @property
    def _unit_ip(self) -> str:
        """Current unit ip."""
        return str(self.model.get_binding(PEER).network.bind_address)

    def _on_cluster_topology_change(self, _):
        """Updates endpoints and (optionally) certificates when the cluster topology changes."""
        logger.info("Cluster topology changed")
        if self.primary_endpoint:
            self._update_relation_endpoints()
            self.unit.status = ActiveStatus()

    def _on_install(self, event: InstallEvent) -> None:
        """Install prerequisites for the application."""
        logger.debug("Install start time: %s", datetime.now())
        self._check_detached_storage()

        self.unit.status = MaintenanceStatus("installing PostgreSQL")

        # Install the charmed PostgreSQL snap.
        self._install_snap_packages(packages=SNAP_PACKAGES)

        cache = snap.SnapCache()
        postgres_snap = cache[POSTGRESQL_SNAP_NAME]
        try:
            postgres_snap.alias("patronictl")
        except snap.SnapError:
            logger.warning("Unable to create patronictl alias")
        try:
            postgres_snap.alias("psql")
        except snap.SnapError:
            logger.warning("Unable to create psql alias")

        # Create the user home directory for the snap_daemon user.
        # This is needed due to https://bugs.launchpad.net/snapd/+bug/2011581.
        try:
            # Input is hardcoded
            subprocess.check_call(["mkdir", "-p", "/home/snap_daemon"])  # noqa: S607
            subprocess.check_call(["chown", "snap_daemon:snap_daemon", "/home/snap_daemon"])  # noqa: S607
            subprocess.check_call(["usermod", "-d", "/home/snap_daemon", "snap_daemon"])  # noqa: S607
        except subprocess.CalledProcessError:
            logger.exception("Unable to create snap_daemon home dir")

        self.unit.status = WaitingStatus("waiting to start PostgreSQL")

    def _on_leader_elected(self, event: LeaderElectedEvent) -> None:
        """Handle the leader-elected event."""
        # The leader sets the needed passwords if they weren't set before.
        for key in (
            USER_PASSWORD_KEY,
            REPLICATION_PASSWORD_KEY,
            REWIND_PASSWORD_KEY,
            MONITORING_PASSWORD_KEY,
            RAFT_PASSWORD_KEY,
            PATRONI_PASSWORD_KEY,
        ):
            if self.get_secret(APP_SCOPE, key) is None:
                self.set_secret(APP_SCOPE, key, new_password())

        if self.has_raft_keys():
            self._raft_reinitialisation()
            return

        # Update the list of the current PostgreSQL hosts when a new leader is elected.
        # Add this unit to the list of cluster members
        # (the cluster should start with only this member).
        if self._unit_ip not in self.members_ips:
            self._add_to_members_ips(self._unit_ip)

        # Remove departing units when the leader changes.
        for ip in self._get_ips_to_remove():
            logger.info("Removing %s from the cluster", ip)
            self._remove_from_members_ips(ip)

        if not self._reconfigure_cluster(event):
            logger.debug("On leader elected failed to reconfigure cluster.")

        self.update_config()

        # Don't update connection endpoints in the first time this event run for
        # this application because there are no primary and replicas yet.
        if not self.is_cluster_initialised:
            logger.debug("Early exit on_leader_elected: Cluster not initialized")
            return

        # Only update the connection endpoints if there is a primary.
        # A cluster can have all members as replicas for some time after
        # a failed switchover, so wait until the primary is elected.
        if self.primary_endpoint:
            self._update_relation_endpoints()
        else:
            self.unit.status = WaitingStatus(PRIMARY_NOT_REACHABLE_MESSAGE)

    def _on_config_changed(self, event) -> None:
        """Handle configuration changes, like enabling plugins."""
        if not self.is_cluster_initialised:
            logger.debug("Defer on_config_changed: cluster not initialised yet")
            event.defer()
            return

        if not self.upgrade.idle:
            logger.debug("Defer on_config_changed: upgrade in progress")
            event.defer()
            return
        # Recover from a stale "connectivity: off" left by an interrupted backup before
        # re-rendering the Patroni configuration below.
        self.reset_stale_connectivity_flag()
        try:
            self._validate_config_options()
            # update config on every run
            self.update_config()
        except psycopg2.OperationalError:
            logger.debug("Defer on_config_changed: Cannot connect to database")
            event.defer()
            return
        except ValueError as e:
            self.unit.status = BlockedStatus("Configuration Error. Please check the logs")
            logger.error("Invalid configuration: %s", str(e))
            return

        if self.is_blocked and "Configuration Error" in self.unit.status.message:
            self.unit.status = ActiveStatus()

        # Update the sync-standby endpoint in the async replication data.
        self.async_replication.update_async_replication_data()

        if not self.unit.is_leader():
            return

        # Enable and/or disable the extensions.
        self.enable_disable_extensions()
        self._unblock_extensions()

    def _unblock_extensions(self) -> None:
        # Unblock the charm after extensions are enabled (only if it's blocked due to application
        # charms requesting extensions).
        if self.unit.status.message != EXTENSIONS_BLOCKING_MESSAGE:
            return

        for relation in [
            *self.model.relations.get("db", []),
            *self.model.relations.get("db-admin", []),
        ]:
            if not self.legacy_db_relation.set_up_relation(relation):
                logger.debug(
                    "Early exit on_config_changed: legacy relation requested extensions that are still disabled"
                )
                return

    def enable_disable_extensions(self, database: str | None = None) -> None:
        """Enable/disable PostgreSQL extensions set through config options.

        Args:
            database: optional database where to enable/disable the extension.
        """
        if self._patroni.get_primary() is None:
            logger.debug("Early exit enable_disable_extensions: standby cluster")
            return
        original_status = self.unit.status
        extensions = {}
        # collect extensions
        for plugin in self.config.plugin_keys():
            enable = self.config[plugin]

            # Enable or disable the plugin/extension.
            extension = "_".join(plugin.split("_")[1:-1])
            if extension == "spi":
                for ext in SPI_MODULE:
                    extensions[ext] = enable
                continue
            extension = PLUGIN_OVERRIDES.get(extension, extension)
            if self._check_extension_dependencies(extension, enable):
                self.unit.status = BlockedStatus(EXTENSIONS_DEPENDENCY_MESSAGE)
                return
            extensions[extension] = enable
        if self.is_blocked and self.unit.status.message == EXTENSIONS_DEPENDENCY_MESSAGE:
            self.unit.status = ActiveStatus()
            original_status = self.unit.status
        self.unit.status = WaitingStatus("Updating extensions")
        try:
            self.postgresql.enable_disable_extensions(extensions, database)
        except psycopg2.errors.DependentObjectsStillExist as e:  # ty: ignore[unresolved-attribute]  # dynamically defined by psycopg2 C extension
            logger.error(
                "Failed to disable plugin: %s\nWas the plugin enabled manually? If so, update charm config with `juju config postgresql-k8s plugin_<plugin_name>_enable=True`",
                str(e),
            )
            self.unit.status = BlockedStatus(EXTENSION_OBJECT_MESSAGE)
            return
        except PostgreSQLEnableDisableExtensionError as e:
            logger.exception("failed to change plugins: %s", str(e))
        if original_status.message == EXTENSION_OBJECT_MESSAGE:
            self.unit.status = ActiveStatus()
            return
        self._restore_unit_status(original_status)

    def _check_extension_dependencies(self, extension: str, enable: bool) -> bool:
        skip = False
        if enable and extension in REQUIRED_PLUGINS:
            for ext in REQUIRED_PLUGINS[extension]:
                if not self.config[f"plugin_{ext}_enable"]:
                    skip = True
                    logger.exception(
                        "cannot enable %s, extension required %s to be enabled before",
                        extension,
                        ext,
                    )
        return skip

    def _get_ips_to_remove(self) -> set[str]:
        """List the IPs that were part of the cluster but departed."""
        old = self.members_ips
        current = self._units_ips
        return old - current

    def _can_start(self, event: StartEvent) -> bool:
        """Returns whether the workload can be started on this unit."""
        self._check_detached_storage()

        # Safeguard against starting while upgrading.
        if not self.upgrade.idle:
            logger.debug("Defer on_start: Cluster is upgrading")
            event.defer()
            return False

        if self.has_raft_keys():
            logger.debug("Early exit on_start: Raft recovery in process")
            return False

        return True

    def _on_start(self, event: StartEvent) -> None:
        """Handle the start event."""
        if not self._can_start(event):
            return

        # Recover from a stale "connectivity: off" left by an interrupted backup before
        # the cluster is rendered/started.
        self.reset_stale_connectivity_flag()

        try:
            postgres_password = self._get_password()
        except ModelError:
            logger.debug("_on_start: secrets not yet available")
            postgres_password = None
        # If the leader was not elected (and the needed passwords were not generated yet),
        # the cluster cannot be bootstrapped yet.
        if not postgres_password or not self._replication_password:
            logger.info("leader not elected and/or passwords not yet generated")
            self.unit.status = WaitingStatus("awaiting passwords generation")
            event.defer()
            return

        self._update_member_ip()
        # Update the async replication data with the current unit IP.
        self.async_replication.update_async_replication_data()

        self.unit.set_workload_version(self._patroni.get_postgresql_version() or "")

        # Open port
        try:
            self.unit.open_port("tcp", 5432)
        except ModelError:
            logger.exception("failed to open port")

        # Only the leader can bootstrap the cluster.
        # On replicas, only prepare for starting the instance later.
        if not self.unit.is_leader():
            self._start_replica(event)
            self._restart_services_after_reboot()
            return

        # Bootstrap the cluster in the leader unit.
        self._start_primary(event)
        self._restart_services_after_reboot()

    def _restart_services_after_reboot(self):
        """Restart the Patroni and pgBackRest after a reboot."""
        if self._unit_ip in self.members_ips:
            self._patroni.start_patroni()
            self.backup.start_stop_pgbackrest_service()

    def _restart_metrics_service(self, postgres_snap: snap.Snap) -> None:
        """Restart the monitoring service if the password was rotated."""
        try:
            snap_password = postgres_snap.get("exporter.password")
        except snap.SnapError:
            logger.warning("Early exit: Trying to reset metrics service with no configuration set")
            return None

        if snap_password != self.get_secret(APP_SCOPE, MONITORING_PASSWORD_KEY):
            self._setup_exporter(postgres_snap)

    def _restart_ldap_sync_service(self, postgres_snap: snap.Snap) -> None:
        """Restart the LDAP sync service in case any configuration changed."""
        if not self._patroni.member_started:
            logger.debug("Restart LDAP sync early exit: Patroni has not started yet")
            return

        sync_service = postgres_snap.services["ldap-sync"]

        if not self.is_primary and sync_service["active"]:
            logger.debug("Stopping LDAP sync service. It must only run in the primary")
            postgres_snap.stop(services=["ldap-sync"])

        if self.is_primary and not self.is_ldap_enabled:
            logger.debug("Stopping LDAP sync service")
            postgres_snap.stop(services=["ldap-sync"])
            return

        if self.is_primary and self.is_ldap_enabled:
            self._setup_ldap_sync(postgres_snap)

    def _setup_exporter(self, postgres_snap: snap.Snap | None = None) -> None:
        """Set up postgresql_exporter options."""
        if postgres_snap is None:
            cache = snap.SnapCache()
            postgres_snap = cache[POSTGRESQL_SNAP_NAME]

        postgres_snap.set({
            "exporter.user": MONITORING_USER,
            "exporter.password": self.get_secret(APP_SCOPE, MONITORING_PASSWORD_KEY),
        })

        if postgres_snap.services[MONITORING_SNAP_SERVICE]["active"] is False:
            postgres_snap.start(services=[MONITORING_SNAP_SERVICE], enable=True)
        else:
            postgres_snap.restart(services=[MONITORING_SNAP_SERVICE])

        self.unit_peer_data.update({"exporter-started": "True"})

    def _setup_pgbackrest_exporter(self, postgres_snap: snap.Snap | None = None) -> None:
        """Set up pgbackrest_exporter."""
        if postgres_snap is None:
            cache = snap.SnapCache()
            postgres_snap = cache[POSTGRESQL_SNAP_NAME]

        if postgres_snap.services[PGBACKREST_MONITORING_SNAP_SERVICE]["active"] is False:
            postgres_snap.start(services=[PGBACKREST_MONITORING_SNAP_SERVICE], enable=True)
        else:
            postgres_snap.restart(services=[PGBACKREST_MONITORING_SNAP_SERVICE])

        self.unit_peer_data.update({"pgbackrest-exporter-started": "True"})

    def _setup_ldap_sync(self, postgres_snap: snap.Snap | None = None) -> None:
        """Set up postgresql_ldap_sync options."""
        if postgres_snap is None:
            cache = snap.SnapCache()
            postgres_snap = cache[POSTGRESQL_SNAP_NAME]

        ldap_params = self.get_ldap_parameters()
        ldap_url = urlparse(ldap_params["ldapurl"])
        ldap_host = ldap_url.hostname
        ldap_port = ldap_url.port

        ldap_base_dn = ldap_params["ldapbasedn"]
        ldap_bind_username = ldap_params["ldapbinddn"]
        ldap_bind_password = ldap_params["ldapbindpasswd"]
        ldap_group_mappings = self.postgresql.build_postgresql_group_map(self.config.ldap_map)

        postgres_snap.set({
            "ldap-sync.ldap_host": ldap_host,
            "ldap-sync.ldap_port": ldap_port,
            "ldap-sync.ldap_base_dn": ldap_base_dn,
            "ldap-sync.ldap_bind_username": ldap_bind_username,
            "ldap-sync.ldap_bind_password": ldap_bind_password,
            "ldap-sync.ldap_group_identity": json.dumps(ACCESS_GROUP_IDENTITY),
            "ldap-sync.ldap_group_mappings": json.dumps(ldap_group_mappings),
            "ldap-sync.postgres_host": "127.0.0.1",
            "ldap-sync.postgres_port": DATABASE_PORT,
            "ldap-sync.postgres_database": DATABASE_DEFAULT_NAME,
            "ldap-sync.postgres_username": USER,
            "ldap-sync.postgres_password": self._get_password(),
        })

        logger.debug("Starting LDAP sync service")
        postgres_snap.restart(services=["ldap-sync"])

    def _start_primary(self, event: StartEvent) -> None:
        """Bootstrap the cluster."""
        # Set some information needed by Patroni to bootstrap the cluster.
        if not self._patroni.bootstrap_cluster():
            self.unit.status = BlockedStatus("failed to start Patroni")
            return

        # Assert the member is up and running before marking it as initialised.
        if not self._patroni.member_started:
            logger.debug("Deferring on_start: awaiting for member to start")
            self.unit.status = WaitingStatus("awaiting for member to start")
            event.defer()
            return

        # Create the default postgres database user that is needed for some
        # applications (not charms) like Landscape Server.
        try:
            # This event can be run on a replica if the machines are restarted.
            # For that case, check whether the postgres user already exits.
            users = self.postgresql.list_users()
            if "postgres" not in users:
                self.postgresql.create_user("postgres", new_password(), admin=True)
                # Create the backup user.
            if BACKUP_USER not in users:
                self.postgresql.create_user(BACKUP_USER, new_password(), admin=True)
            if MONITORING_USER not in users:
                # Create the monitoring user.
                self.postgresql.create_user(
                    MONITORING_USER,
                    self.get_secret(APP_SCOPE, MONITORING_PASSWORD_KEY),
                    extra_user_roles=["pg_monitor"],
                )
        except PostgreSQLCreateUserError as e:
            logger.exception(e)
            self.unit.status = BlockedStatus("Failed to create postgres user")
            return
        except PostgreSQLListUsersError:
            logger.warning("Deferriing on_start: Unable to list users")
            event.defer()
            return

        self.postgresql.set_up_database()

        access_groups = self.postgresql.list_access_groups()
        if access_groups != set(ACCESS_GROUPS):
            self.postgresql.create_access_groups()
            self.postgresql.grant_internal_access_group_memberships()

        self.postgresql_client_relation.oversee_users()

        # Set the flag to enable the replicas to start the Patroni service.
        if self._peers is not None:
            self._peers.data[self.app]["cluster_initialised"] = "True"

        # Clear unit data if this unit became a replica after a failover/switchover.
        self._update_relation_endpoints()

        # Enable/disable PostgreSQL extensions if they were set before the cluster
        # was fully initialised.
        self.enable_disable_extensions()

        logger.debug("Active workload time: %s", datetime.now())
        self._set_primary_status_message()

    def _start_replica(self, event) -> None:
        """Configure the replica if the cluster was already initialised."""
        if not self.is_cluster_initialised:
            logger.debug("Deferring on_start: awaiting for cluster to start")
            self.unit.status = WaitingStatus("awaiting for cluster to start")
            event.defer()
            return

        # Member already started, so we can set an ActiveStatus.
        # This can happen after a reboot.
        if self._patroni.member_started:
            self.unit.status = ActiveStatus()
            return

        # Configure Patroni in the replica but don't start it yet.
        self._patroni.configure_patroni_on_unit()

    def _on_get_password(self, event: ActionEvent) -> None:
        """Returns the password for a user as an action response.

        If no user is provided, the password of the operator user is returned.
        """
        username = event.params.get("username", USER)
        if username not in PASSWORD_USERS and self.is_ldap_enabled:
            event.fail("The action can be run only for system users when LDAP is enabled")
            return
        if username not in PASSWORD_USERS:
            event.fail(
                f"The action can be run only for system users or Patroni:"
                f" {', '.join(PASSWORD_USERS)} not {username}"
            )
            return

        event.set_results({"password": self.get_secret(APP_SCOPE, f"{username}-password")})

    def _on_set_password(self, event: ActionEvent) -> None:
        """Set the password for the specified user."""
        # Only leader can write the new password into peer relation.
        if not self.unit.is_leader():
            event.fail("The action can be run only on leader unit")
            return

        if not (username := event.params.get("username")):
            event.fail("The action requires a username")
            return
        if username not in SYSTEM_USERS:
            event.fail(
                "The action can be run only for system users when LDAP is enabled"
                if self.is_ldap_enabled
                else "The action can be run only for system users:"
                f" {', '.join(SYSTEM_USERS)} not {username}"
            )
            return

        password = event.params.get("password", new_password())

        if password == self.get_secret(APP_SCOPE, f"{username}-password"):
            event.log("The old and new passwords are equal.")
            event.set_results({"password": password})
            return

        # Ensure all members are ready before trying to reload Patroni
        # configuration to avoid errors (like the API not responding in
        # one instance because PostgreSQL and/or Patroni are not ready).
        if not self._patroni.are_all_members_ready():
            event.fail(
                "Failed changing the password: Not all members healthy or finished initial sync."
            )
            return

        replication_offer_relation = self.model.get_relation(REPLICATION_OFFER_RELATION)
        if (
            replication_offer_relation is not None
            and not self.async_replication.is_primary_cluster()
        ):
            # Update the password in the other cluster PostgreSQL primary instance.
            other_cluster_endpoints = self.async_replication.get_all_primary_cluster_endpoints()
            other_cluster_primary = self._patroni.get_primary(
                alternative_endpoints=other_cluster_endpoints
            )
            other_cluster_primary_ip = next(
                replication_offer_relation.data[unit].get("private-address")
                for unit in replication_offer_relation.units
                if unit.name.replace("/", "-") == other_cluster_primary
            )
            try:
                self.postgresql.update_user_password(
                    username, password, database_host=other_cluster_primary_ip
                )
            except PostgreSQLUpdateUserPasswordError as e:
                logger.exception(e)
                event.fail("Failed changing the password.")
                return
        elif self.model.get_relation(REPLICATION_CONSUMER_RELATION) is not None:
            event.fail(
                "Failed changing the password: This action can be ran only in the cluster from the offer side."
            )
            return
        else:
            # Update the password in this cluster PostgreSQL primary instance.
            try:
                self.postgresql.update_user_password(username, password)
            except PostgreSQLUpdateUserPasswordError as e:
                logger.exception(e)
                event.fail("Failed changing the password.")
                return

        # Update the password in the secret store.
        self.set_secret(APP_SCOPE, f"{username}-password", password)

        # Update and reload Patroni configuration in this unit to use the new password.
        # Other units Patroni configuration will be reloaded in the peer relation changed event.
        self.update_config()

        event.set_results({"password": password})

    def _on_promote_to_primary(self, event: ActionEvent) -> None:
        if event.params.get("scope") == "cluster":
            return self.async_replication.promote_to_primary(event)
        elif event.params.get("scope") == "unit":
            return self.promote_primary_unit(event)
        else:
            event.fail("Scope should be either cluster or unit")

    def promote_primary_unit(self, event: ActionEvent) -> None:
        """Handles promote to primary for unit scope."""
        if event.params.get("force"):
            if self.has_raft_keys():
                self.unit_peer_data.update({"raft_candidate": "True"})
                if self.unit.is_leader():
                    self._raft_reinitialisation()
                return
            event.fail("Raft is not stuck")
        else:
            if self.has_raft_keys():
                event.fail("Raft is stuck. Set force to reinitialise with new primary")
                return
            try:
                self._patroni.switchover(self._member_name)
            except SwitchoverNotSyncError:
                event.fail("Unit is not sync standby")
            except SwitchoverFailedError:
                event.fail("Switchover failed or timed out, check the logs for details")

    def _on_update_status(self, _) -> None:
        """Update the unit status message and users list in the database."""
        if not self._can_run_on_update_status():
            return

        # Periodic driver for the recovery: a unit left "off" by an interrupted backup
        # heals on the next tick instead of waiting for a config change or a restart.
        self.reset_stale_connectivity_flag()

        if (
            self.is_cluster_restoring_backup or self.is_cluster_restoring_to_time
        ) and not self._was_restore_successful():
            return

        if self._handle_processes_failures():
            return

        self.postgresql_client_relation.oversee_users()
        if self.primary_endpoint:
            self._update_relation_endpoints()

        if not self._patroni.member_started and self._patroni.is_member_isolated:
            self._patroni.restart_patroni()
            return

        # Update the sync-standby endpoint in the async replication data.
        self.async_replication.update_async_replication_data()

        self.backup.coordinate_stanza_fields()

        self._set_primary_status_message()

        # Restart topology observer if it is gone
        self._observer.start_observer()

    def _was_restore_successful(self) -> bool:
        if self.is_cluster_restoring_to_time and all(self.is_pitr_failed()):
            logger.error(
                "Restore failed: database service failed to reach point-in-time-recovery target. "
                "You can launch another restore with different parameters"
            )
            self.log_pitr_last_transaction_time()
            self.unit.status = BlockedStatus(CANNOT_RESTORE_PITR)
            return False

        if "failed" in self._patroni.get_member_status(self._member_name):
            logger.error("Restore failed: database service failed to start")
            self.unit.status = BlockedStatus("Failed to restore backup")
            return False

        if not self._patroni.member_started:
            logger.debug("Restore check early exit: Patroni has not started yet")
            return False

        restoring_backup = self.app_peer_data.get("restoring-backup")
        restore_timeline = self.app_peer_data.get("restore-timeline")
        restore_to_time = self.app_peer_data.get("restore-to-time")
        try:
            current_timeline = self.postgresql.get_current_timeline()
        except PostgreSQLGetCurrentTimelineError:
            logger.debug("Restore check early exit: can't get current wal timeline")
            return False

        # Remove the restoring backup flag and the restore stanza name.
        self.app_peer_data.update({
            "restoring-backup": "",
            "restore-stanza": "",
            "restore-to-time": "",
            "restore-timeline": "",
        })
        self.update_config()
        self.restore_patroni_restart_condition()

        logger.info(
            "Restored"
            f"{f' to {restore_to_time}' if restore_to_time else ''}"
            f"{f' from timeline {restore_timeline}' if restore_timeline and not restoring_backup else ''}"
            f"{f' from backup {self.backup._parse_backup_id(restoring_backup)[0]}' if restoring_backup else ''}"
            f". Currently tracking the newly created timeline {current_timeline}."
        )

        can_use_s3_repository, validation_message = self.backup.can_use_s3_repository()
        if not can_use_s3_repository:
            self.app_peer_data.update({
                "stanza": "",
                "s3-initialization-start": "",
                "s3-initialization-done": "",
                "s3-initialization-block-message": validation_message,
            })

        return True

    def _can_run_on_update_status(self) -> bool:
        if not self.is_cluster_initialised:
            return False

        if self.has_raft_keys():
            logger.debug("Early exit on_update_status: Raft recovery in progress")
            return False

        if not self.upgrade.idle:
            logger.debug("Early exit on_update_status: upgrade in progress")
            return False

        if self.is_blocked and self.unit.status.message not in S3_BLOCK_MESSAGES:
            # If charm was failing to disable plugin, try again (user may have removed the objects)
            if self.unit.status.message == EXTENSION_OBJECT_MESSAGE:
                self.enable_disable_extensions()
            logger.debug("on_update_status early exit: Unit is in Blocked status")
            return False

        return True

    def _handle_processes_failures(self) -> bool:
        """Handle Patroni and PostgreSQL OS processes failures.

        Returns:
            a bool indicating whether the charm performed any action.
        """
        # Restart the PostgreSQL process if it was frozen (in that case, the Patroni
        # process is running by the PostgreSQL process not).
        if self._unit_ip in self.members_ips and self._patroni.member_inactive:
            try:
                logger.info("restarted PostgreSQL because it was not running")
                self._patroni.restart_patroni()
                self._observer.start_observer()
                return True
            except RetryError:
                logger.error("failed to restart PostgreSQL after checking that it was not running")
                return False

        return False

    def _set_primary_status_message(self) -> None:
        """Display 'Primary' in the unit status message if the current unit is the primary."""
        try:
            if self.unit.is_leader() and "s3-initialization-block-message" in self.app_peer_data:
                self.unit.status = BlockedStatus(
                    self.app_peer_data["s3-initialization-block-message"]
                )
                return
            if (
                self._patroni.get_primary(unit_name_pattern=True) == self.unit.name
                or self.is_standby_leader
            ):
                danger_state = ""
                if not self._patroni.has_raft_quorum():
                    danger_state = " (read-only)"
                elif len(self._patroni.get_running_cluster_members()) < self.app.planned_units():
                    danger_state = " (degraded)"
                self.unit.status = ActiveStatus(
                    f"{'Standby' if self.is_standby_leader else 'Primary'}{danger_state}"
                )
            elif self._patroni.member_started:
                self.unit.status = ActiveStatus()
        except (RetryError, ConnectionError) as e:
            logger.error(f"failed to get primary with error {e}")

    def _update_certificate(self) -> None:
        """Updates the TLS certificate if the unit IP changes."""
        # Request the certificate only if there is already one. If there isn't,
        # the certificate will be generated in the relation joined event when
        # relating to the TLS Certificates Operator.
        if all(self.tls.get_tls_files()):
            self.tls._request_certificate(self.get_secret("unit", "private-key"))

    @property
    def is_blocked(self) -> bool:
        """Returns whether the unit is in a blocked state."""
        return isinstance(self.unit.status, BlockedStatus)

    def _get_password(self) -> str | None:
        """Get operator user password.

        Returns:
            The password from the peer relation or None if the
            password has not yet been set by the leader.
        """
        return self.get_secret(APP_SCOPE, USER_PASSWORD_KEY)

    @property
    def _replication_password(self) -> str | None:
        """Get replication user password.

        Returns:
            The password from the peer relation or None if the
            password has not yet been set by the leader.
        """
        return self.get_secret(APP_SCOPE, REPLICATION_PASSWORD_KEY)

    def _install_snap_packages(
        self, packages: list[tuple[str, dict]], refresh: bool = False
    ) -> None:
        """Installs package(s) to container.

        Args:
            packages: list of packages to install.
            refresh: whether to refresh the snap if it's
                already present.
        """
        for snap_name, snap_version in packages:
            try:
                snap_cache = snap.SnapCache()
                snap_package = snap_cache[snap_name]

                if not snap_package.present or refresh:
                    if revision := snap_version.get("revision"):
                        try:
                            revision = revision[platform.machine()]
                        except Exception:
                            logger.error("Unavailable snap architecture %s", platform.machine())
                            raise
                        channel = snap_version.get("channel", "")
                        snap_package.ensure(
                            snap.SnapState.Latest, revision=revision, channel=channel
                        )
                        snap_package.hold()
                    else:
                        snap_package.ensure(snap.SnapState.Latest, channel=snap_version["channel"])
            except (snap.SnapError, snap.SnapNotFoundError) as e:
                logger.error(
                    "An exception occurred when installing %s. Reason: %s", snap_name, str(e)
                )
                raise

    def _on_remove(self, _) -> None:
        """Remove the charmed-postgresql snap on app teardown, before the machine goes away."""
        try:
            postgres_snap = snap.SnapCache()[POSTGRESQL_SNAP_NAME]
            if not postgres_snap.present:
                return
            # Stop the services so nothing keeps the storages busy while unmounting them.
            postgres_snap.stop(disable=True)
        except (snap.SnapError, snap.SnapNotFoundError):
            logger.exception("Failed to stop charmed-postgresql snap services")
            return
        # Juju only unmounts the storages after this hook, and snapd refuses to remove the
        # snap while anything is mounted under its data directories, so unmount them here.
        # Unmounting leaves the storage contents untouched.
        for name, storage in self.meta.storages.items():
            if not storage.location:
                continue
            # `mountpoint` also detects bind mounts (unlike `os.path.ismount`), which is
            # how Juju attaches rootfs storage.
            if subprocess.run(["/usr/bin/mountpoint", "-q", storage.location]).returncode != 0:  # noqa: S603
                continue
            try:
                subprocess.run(  # noqa: S603
                    ["/usr/bin/umount", storage.location],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as e:
                logger.error(
                    "Skipping charmed-postgresql snap removal: failed to unmount %s storage: %s",
                    name,
                    e.stderr,
                )
                return
        try:
            postgres_snap.ensure(snap.SnapState.Absent)
        except snap.SnapError:
            # Don't fail the hook: an error here would block the removal of the unit.
            logger.exception("Failed to remove charmed-postgresql snap")

    def _is_storage_attached(self) -> bool:
        """Returns if storage is attached."""
        try:
            # Storage path is constant
            subprocess.check_call(["/usr/bin/mountpoint", "-q", str(self._storage_path)])  # noqa: S603
            return True
        except subprocess.CalledProcessError:
            return False

    @property
    def _peers(self) -> Relation | None:
        """Fetch the peer relation.

        Returns:
             A:class:`ops.model.Relation` object representing
             the peer relation.
        """
        return self.model.get_relation(PEER)

    def push_tls_files_to_workload(self) -> bool:
        """Move TLS files to the PostgreSQL storage path and enable TLS."""
        key, ca, cert = self.tls.get_tls_files()
        if key is not None:
            self._patroni.render_file(f"{PATRONI_CONF_PATH}/{TLS_KEY_FILE}", key, 0o600)
        if ca is not None:
            self._patroni.render_file(f"{PATRONI_CONF_PATH}/{TLS_CA_FILE}", ca, 0o600)
        if cert is not None:
            self._patroni.render_file(f"{PATRONI_CONF_PATH}/{TLS_CERT_FILE}", cert, 0o600)

        try:
            return self.update_config()
        except Exception:
            logger.exception("TLS files failed to push. Error in config update")
            return False

    def push_ca_file_into_workload(self, secret_name: str) -> bool:
        """Move CA certificates file into the PostgreSQL storage path."""
        certs = self.get_secret(UNIT_SCOPE, secret_name)
        if certs is not None:
            certs_file = Path(self._certs_path, f"{secret_name}.crt")
            certs_file.write_text(certs)
            subprocess.check_call([UPDATE_CERTS_BIN_PATH])  # noqa: S603

        try:
            return self.update_config()
        except Exception:
            logger.exception("CA file failed to push. Error in config update")
            return False

    def clean_ca_file_from_workload(self, secret_name: str) -> bool:
        """Cleans up CA certificates from the PostgreSQL storage path."""
        certs_file = Path(self._certs_path, f"{secret_name}.crt")
        certs_file.unlink()

        subprocess.check_call([UPDATE_CERTS_BIN_PATH])  # noqa: S603

        try:
            return self.update_config()
        except Exception:
            logger.exception("CA file failed to clean. Error in config update")
            return False

    def _restore_unit_status(self, status: StatusBase) -> None:
        """Restore a previously cached unit status.

        The status getter can return statuses that the setter rejects (e.g. an
        "error" status left over from a previously failed hook). Skip restoring
        any status juju does not allow us to set, to avoid an InvalidStatusError
        that would deadlock the unit.
        """
        if isinstance(status, ActiveStatus | BlockedStatus | MaintenanceStatus | WaitingStatus):
            self.unit.status = status

    def _check_detached_storage(self) -> None:
        """Wait for storage to become available.

        Workaround for lxd containers not getting storage attached on startups.

        Args:
            event: the event that triggered this handler
        """
        cached_status = self.unit.status
        for attempt in Retrying(stop=stop_after_attempt(10), wait=wait_fixed(1), reraise=True):
            with attempt:
                if not self._is_storage_attached():
                    logger.error("Data directory not attached.")
                    self.unit.status = WaitingStatus("Data directory not attached")
                    raise StorageUnavailableError()
        self._restore_unit_status(cached_status)

    def _restart(self, event: RunWithLock) -> None:
        """Restart PostgreSQL."""
        if not self._patroni.are_all_members_ready():
            logger.debug("Early exit _restart: not all members ready yet")
            event.defer()
            return

        try:
            self._patroni.restart_postgresql()
            if self._peers is not None:
                self._peers.data[self.unit]["postgresql_restarted"] = "True"
        except RetryError:
            error_message = "failed to restart PostgreSQL"
            logger.exception(error_message)
            self.unit.status = BlockedStatus(error_message)
            return

        try:
            for attempt in Retrying(wait=wait_fixed(3), stop=stop_after_delay(300)):
                with attempt:
                    if not self._can_connect_to_postgresql:
                        raise CannotConnectError
        except Exception:
            logger.exception("Unable to reconnect to postgresql")

        # Start or stop the pgBackRest TLS server service when TLS certificate change.
        self.backup.start_stop_pgbackrest_service()

    @property
    def _is_workload_running(self) -> bool:
        """Returns whether the workload is running (in an active state)."""
        snap_cache = snap.SnapCache()
        charmed_postgresql_snap = snap_cache["charmed-postgresql"]
        if not charmed_postgresql_snap.present:
            return False

        return charmed_postgresql_snap.services["patroni"]["active"]

    @cached_property
    def cpu_count(self) -> int:
        """Property with numbers of cpus."""
        if cpus := os.cpu_count():
            return cpus
        return 0

    @property
    def _can_connect_to_postgresql(self) -> bool:
        try:
            for attempt in Retrying(stop=stop_after_delay(10), wait=wait_fixed(3)):
                with attempt:
                    if not self.postgresql.get_postgresql_timezones():
                        logger.debug("Cannot connect to database (CannotConnectError)")
                        raise CannotConnectError
        except RetryError:
            logger.debug("Cannot connect to database (RetryError)")
            return False
        return True

    def _calculate_max_worker_processes(self) -> str | None:
        """Calculate cpu_max_worker_processes configuration value."""
        if self.config.cpu_max_worker_processes == "auto":
            # auto = minimum(8, 2 * vCores)
            return str(min(8, 2 * self.cpu_count))
        elif self.config.cpu_max_worker_processes is not None:
            value = self.config.cpu_max_worker_processes
            cap = 10 * self.cpu_count
            if value > cap:
                raise ValueError(
                    f"max_worker_processes value {value} exceeds maximum allowed "
                    f"of {cap} (10 * vCores). Please set a value <= {cap}."
                )
            return str(value)
        return None

    def _validate_worker_config_value(self, param_name: str, value: int) -> str:
        """Shared validation logic for worker process parameters.

        Args:
            param_name: The configuration parameter name (for error messages)
            value: The integer value to validate

        Returns:
            String representation of the validated value

        Raises:
            ValueError: If value is less than 2 or exceeds 10 * vCores
        """
        cap = 10 * self.cpu_count
        if value > cap:
            raise ValueError(
                f"{param_name} value {value} exceeds maximum allowed "
                f"of {cap} (10 * vCores). Please set a value <= {cap}."
            )
        return str(value)

    def _calculate_max_parallel_workers(self, base_max_workers: int) -> str | None:
        """Calculate cpu_max_parallel_workers configuration value."""
        if self.config.cpu_max_parallel_workers == "auto":
            return str(base_max_workers)
        elif self.config.cpu_max_parallel_workers is not None:
            # Validate the value first
            validated_value_str = self._validate_worker_config_value(
                "cpu_max_parallel_workers", self.config.cpu_max_parallel_workers
            )
            # Apply the min constraint with base_max_workers
            return str(min(int(validated_value_str), base_max_workers))
        return None

    def _calculate_max_parallel_maintenance_workers(self, base_max_workers: int) -> str | None:
        """Calculate cpu_max_parallel_maintenance_workers configuration value."""
        if self.config.cpu_max_parallel_maintenance_workers == "auto":
            return str(base_max_workers)
        elif self.config.cpu_max_parallel_maintenance_workers is not None:
            return self._validate_worker_config_value(
                "cpu_max_parallel_maintenance_workers",
                self.config.cpu_max_parallel_maintenance_workers,
            )
        return None

    def _calculate_max_logical_replication_workers(self, base_max_workers: int) -> str | None:
        """Calculate cpu_max_logical_replication_workers configuration value."""
        if self.config.cpu_max_logical_replication_workers == "auto":
            return str(base_max_workers)
        elif self.config.cpu_max_logical_replication_workers is not None:
            return self._validate_worker_config_value(
                "cpu_max_logical_replication_workers",
                self.config.cpu_max_logical_replication_workers,
            )
        return None

    def _calculate_max_sync_workers_per_subscription(self, base_max_workers: int) -> str | None:
        """Calculate cpu_max_sync_workers_per_subscription configuration value."""
        if self.config.cpu_max_sync_workers_per_subscription == "auto":
            return str(base_max_workers)
        elif self.config.cpu_max_sync_workers_per_subscription is not None:
            return self._validate_worker_config_value(
                "cpu_max_sync_workers_per_subscription",
                self.config.cpu_max_sync_workers_per_subscription,
            )
        return None

    def _calculate_worker_process_config(self) -> dict[str, str]:
        """Calculate worker process configuration values.

        Handles 'auto' values and capping logic for worker process parameters.
        Returns a dictionary with the calculated values ready for PostgreSQL.
        """
        result: dict[str, str] = {}

        # Calculate cpu_max_worker_processes (baseline for other worker configs)
        cpu_max_worker_processes_value = self._calculate_max_worker_processes()
        if cpu_max_worker_processes_value is not None:
            result["max_worker_processes"] = cpu_max_worker_processes_value

        # Get the effective cpu_max_worker_processes for dependent configs
        # Use the calculated value, or fall back to PostgreSQL default (8)
        base_max_workers = int(result.get("max_worker_processes", "8"))

        # Calculate other worker parameters
        cpu_max_parallel_workers_value = self._calculate_max_parallel_workers(base_max_workers)
        if cpu_max_parallel_workers_value is not None:
            result["max_parallel_workers"] = cpu_max_parallel_workers_value

        cpu_max_parallel_maintenance_workers_value = (
            self._calculate_max_parallel_maintenance_workers(base_max_workers)
        )
        if cpu_max_parallel_maintenance_workers_value is not None:
            result["max_parallel_maintenance_workers"] = cpu_max_parallel_maintenance_workers_value

        cpu_max_logical_replication_workers_value = (
            self._calculate_max_logical_replication_workers(base_max_workers)
        )
        if cpu_max_logical_replication_workers_value is not None:
            result["max_logical_replication_workers"] = cpu_max_logical_replication_workers_value

        cpu_max_sync_workers_per_subscription_value = (
            self._calculate_max_sync_workers_per_subscription(base_max_workers)
        )
        if cpu_max_sync_workers_per_subscription_value is not None:
            result["max_sync_workers_per_subscription"] = (
                cpu_max_sync_workers_per_subscription_value
            )

        return result

    def _api_update_config(self) -> bool:
        # Use config value if set, calculate otherwise
        max_connections = (
            self.config.experimental_max_connections
            if self.config.experimental_max_connections
            else max(4 * (os.cpu_count() or 1), 100)
        )

        # Build parameters for Patroni API update (restart-required parameters)
        cfg_patch = {
            "max_connections": max_connections,
            "max_prepared_transactions": self.config.memory_max_prepared_transactions,
            "shared_buffers": self.config.memory_shared_buffers,
            "wal_keep_size": self.config.durability_wal_keep_size,
        }

        # Add restart-required worker process parameters via Patroni API
        worker_configs = self._calculate_worker_process_config()
        if "max_worker_processes" in worker_configs:
            cfg_patch["max_worker_processes"] = int(worker_configs["max_worker_processes"])
        if "max_logical_replication_workers" in worker_configs:
            cfg_patch["max_logical_replication_workers"] = int(
                worker_configs["max_logical_replication_workers"]
            )

        base_patch = {
            **self._patroni.synchronous_configuration,
            "maximum_lag_on_failover": self.config.durability_maximum_lag_on_failover,
        }
        if primary_endpoint := self.async_replication.get_primary_cluster_endpoint():
            base_patch["standby_cluster"] = {"host": primary_endpoint}
        try:
            self._patroni.bulk_update_parameters_controller_by_patroni(cfg_patch, base_patch)
        except RetryError:
            return False
        return True

    def _build_postgresql_parameters(self) -> dict[str, str] | None:
        """Build PostgreSQL configuration parameters.

        Returns:
            Dictionary of PostgreSQL parameters or None if base parameters couldn't be built.
        """
        limit_memory = None
        if self.config.profile_limit_memory:
            limit_memory = self.config.profile_limit_memory * 10**6

        # Build PostgreSQL parameters.
        pg_parameters = self.postgresql.build_postgresql_parameters(
            dict(self.model.config), self.get_available_memory(), limit_memory
        )

        # Calculate and add worker process configurations
        # All worker configs (both restart-required and non-restart-required) go to patroni.yml
        # Patroni will detect which parameters need restart and mark them as pending_restart
        worker_config = self._calculate_worker_process_config()
        if pg_parameters is not None:
            pg_parameters.update(worker_config)
        else:
            pg_parameters = worker_config

        # Add WAL compression configuration
        if self.config.cpu_wal_compression is not None:
            if pg_parameters is None:
                pg_parameters = {}
            pg_parameters["wal_compression"] = "on" if self.config.cpu_wal_compression else "off"

        return pg_parameters

    def update_config(self, is_creating_backup: bool = False, no_peers: bool = False) -> bool:
        """Updates Patroni config file based on the existence of the TLS files."""
        enable_tls = self.is_tls_enabled

        # Build PostgreSQL parameters
        pg_parameters = self._build_postgresql_parameters()

        # Update and reload configuration based on TLS files availability.
        self._patroni.render_patroni_yml_file(
            connectivity=self.is_connectivity_enabled,
            is_creating_backup=is_creating_backup,
            enable_ldap=self.is_ldap_enabled,
            enable_tls=enable_tls,
            backup_id=self.app_peer_data.get("restoring-backup"),
            pitr_target=self.app_peer_data.get("restore-to-time"),
            restore_timeline=self.app_peer_data.get("restore-timeline"),
            restore_to_latest=self.app_peer_data.get("restore-to-time", None) == "latest",
            stanza=self.app_peer_data.get("stanza", self.unit_peer_data.get("stanza")),
            restore_stanza=self.app_peer_data.get("restore-stanza"),
            parameters=pg_parameters,
            no_peers=no_peers,
            user_databases_map=self.relations_user_databases_map,
        )
        if no_peers:
            return True

        if not self._is_workload_running:
            # If Patroni/PostgreSQL has not started yet and TLS relations was initialised,
            # then mark TLS as enabled. This commonly happens when the charm is deployed
            # in a bundle together with the TLS certificates operator. This flag is used to
            # know when to call the Patroni API using HTTP or HTTPS.
            self.unit_peer_data.update({"tls": "enabled" if enable_tls else ""})
            self.postgresql_client_relation.update_endpoints()
            logger.debug("Early exit update_config: Workload not started yet")
            return True

        if not self._patroni.member_started:
            # Potentially expired cert reloading and deferring
            self._patroni.reload_patroni_configuration()
            self.unit_peer_data.update({"tls": "enabled" if enable_tls else ""})
            logger.debug("Early exit update_config: Patroni not started yet")
            return False

        # Try to connect
        if not self._can_connect_to_postgresql:
            logger.warning("Early exit update_config: Cannot connect to Postgresql")
            return False

        if not self._api_update_config():
            logger.warning("Early exit update_config: Unable to patch Patroni API")
            return False

        self._handle_postgresql_restart_need(
            self.unit_peer_data.get("config_hash") != self.generate_config_hash
        )

        cache = snap.SnapCache()
        postgres_snap = cache[POSTGRESQL_SNAP_NAME]

        if not snap_refreshed(postgres_snap.revision):
            logger.debug("Early exit: snap was not refreshed to the right version yet")
            return True

        self._restart_metrics_service(postgres_snap)
        self._restart_ldap_sync_service(postgres_snap)

        self.unit_peer_data.update({
            "user_hash": self.generate_user_hash,
            "config_hash": self.generate_config_hash,
        })
        if self.unit.is_leader():
            self.app_peer_data.update({"user_hash": self.generate_user_hash})
        return True

    def _validate_config_options(self) -> None:
        """Validates specific config options that need access to the database or to the TLS status."""
        if (
            self.config.instance_default_text_search_config
            not in self.postgresql.get_postgresql_text_search_configs()
        ):
            raise ValueError(
                "instance_default_text_search_config config option has an invalid value"
            )

        if not self.postgresql.validate_group_map(self.config.ldap_map):
            raise ValueError("ldap_map config option has an invalid value")

        if not self.postgresql.validate_date_style(self.config.request_date_style or ""):
            raise ValueError("request_date_style config option has an invalid value")

        if self.config.request_time_zone not in self.postgresql.get_postgresql_timezones():
            raise ValueError("request_time_zone config option has an invalid value")

        if (
            self.config.storage_default_table_access_method
            not in self.postgresql.get_postgresql_default_table_access_methods()
        ):
            raise ValueError(
                "storage_default_table_access_method config option has an invalid value"
            )

    def _handle_postgresql_restart_need(self, config_changed: bool) -> None:
        """Handle PostgreSQL restart need based on the TLS configuration and configuration changes."""
        restart_postgresql = self.is_tls_enabled != self.postgresql.is_tls_enabled()
        try:
            self._patroni.reload_patroni_configuration()
            self.unit_peer_data.update({"tls": "enabled" if self.is_tls_enabled else ""})
        except Exception as e:
            logger.error(f"Reload patroni call failed! error: {e!s}")

        if config_changed and not restart_postgresql:
            # Wait for some more time than the Patroni's loop_wait default value (10 seconds),
            # which tells how much time Patroni will wait before checking the configuration
            # file again to reload it.
            try:
                for attempt in Retrying(stop=stop_after_attempt(5), wait=wait_fixed(3)):
                    with attempt:
                        restart_postgresql = (
                            restart_postgresql or self.postgresql.is_restart_pending()
                        )
                        if not restart_postgresql:
                            raise Exception
            except RetryError:
                # Ignore the error, as it happens only to indicate that the configuration has not changed.
                pass
        elif restart_postgresql:
            try:
                self._patroni.get_patroni_health()
            except RetryError:
                logger.warning("Unable to get health endpoint after switching tls")

        self.postgresql_client_relation.update_endpoints()

        # Restart PostgreSQL if TLS configuration has changed
        # (so the both old and new connections use the configuration).
        if restart_postgresql:
            logger.info("PostgreSQL restart required")
            if self._peers is not None:
                self._peers.data[self.unit].pop("postgresql_restarted", None)
            self.on[str(self.restart_manager.name)].acquire_lock.emit()

    def _update_relation_endpoints(self) -> None:
        """Updates endpoints and read-only endpoint in all relations."""
        self.postgresql_client_relation.update_endpoints()
        self.legacy_db_relation.update_endpoints()
        self.legacy_db_admin_relation.update_endpoints()

    def get_available_memory(self) -> int:
        """Returns the system available memory in bytes."""
        with open("/proc/meminfo") as meminfo:
            for line in meminfo:
                if "MemTotal" in line:
                    return int(line.split()[1]) * 1024

        return 0

    @property
    def client_relations(self) -> list[Relation]:
        """Return the list of established client relations."""
        relations = []
        for relation_name in ["database", "db", "db-admin"]:
            for relation in self.model.relations.get(relation_name, []):
                relations.append(relation)
        return relations

    @property
    def relations_user_databases_map(self) -> dict:
        """Returns a user->databases map for all relations."""
        # Copy relations users directly instead of waiting for them to be created
        user_database_map = self._collect_user_relations()

        if not self.is_cluster_initialised or not self._patroni.member_started:
            user_database_map.update({
                USER: "all",
                REPLICATION_USER: "all",
                REWIND_USER: "all",
            })
            return user_database_map
        try:
            for user in self.postgresql.list_users(current_host=self.is_connectivity_enabled):
                if user in (
                    "backup",
                    "monitoring",
                    "operator",
                    "postgres",
                    "replication",
                    "rewind",
                ):
                    continue
                if databases := ",".join(
                    sorted(
                        self.postgresql.list_accessible_databases_for_user(
                            user, current_host=self.is_connectivity_enabled
                        )
                    )
                ):
                    user_database_map[user] = databases
                else:
                    logger.debug(f"User {user} has no databases to connect to")
                # Add "landscape" superuser by default to the list when the "db-admin" relation is present
                # or when the "database" relation has "extra-user-roles" set to "SUPERUSER" (which may mean
                # that PgBouncer is related to the database and there is the possibility that Landscape
                # is related to it).
                if any(
                    True
                    for relation in self.client_relations
                    if relation.name == "db-admin"  # Possibly Landscape relation.
                    or (
                        relation.name == "database"
                        and relation.data[relation.app].get("extra-user-roles") == "SUPERUSER"
                    )  # PgBouncer (which may be related to Landscape).
                ):
                    user_database_map["landscape"] = "all"
            if self.postgresql.list_access_groups(
                current_host=self.is_connectivity_enabled
            ) != set(ACCESS_GROUPS):
                user_database_map.update({
                    USER: "all",
                    REPLICATION_USER: "all",
                    REWIND_USER: "all",
                })
            return user_database_map
        except PostgreSQLListUsersError:
            logger.debug("relations_user_databases_map: Unable to get users")
            return {USER: "all", REPLICATION_USER: "all", REWIND_USER: "all"}

    def _collect_user_relations(self) -> dict[str, str]:
        user_db_pairs = {}
        for relation in self.client_relations:
            user = f"relation-{relation.id}"
            if relation.name == "database":
                if (
                    database
                    := self.postgresql_client_relation.database_provides.fetch_relation_field(
                        relation.id, "database"
                    )
                ):
                    user_db_pairs[user] = database
            else:
                if database := self.get_secret(APP_SCOPE, f"{user}-database"):
                    user_db_pairs[user] = database
        return user_db_pairs

    @cached_property
    def generate_user_hash(self) -> str:
        """Generate expected user and database hash."""
        return shake_128(str(self._collect_user_relations()).encode()).hexdigest(16)

    @cached_property
    def generate_config_hash(self) -> str:
        """Generate current configuration hash."""
        return shake_128(str(self.config.dict()).encode()).hexdigest(16)

    def override_patroni_restart_condition(
        self, new_condition: str, repeat_cause: str | None
    ) -> bool:
        """Temporary override Patroni systemd service restart condition.

        Executes only on current unit.

        Args:
            new_condition: new Patroni systemd service restart condition.
            repeat_cause: whether this field is equal to the last success override operation repeat cause, Patroni
                restart condition will be overridden (keeping the original restart condition reference untouched) and
                success code will be returned. But if this field is distinct from previous repeat cause or None,
                repeated operation will cause failure code will be returned.
        """
        current_condition = self._patroni.get_patroni_restart_condition()
        if "overridden-patroni-restart-condition" in self.unit_peer_data:
            original_condition = self.unit_peer_data["overridden-patroni-restart-condition"]
            if repeat_cause is None:
                logger.error(
                    f"failure trying to override patroni restart condition to {new_condition}"
                    f"as it already overridden from {original_condition} to {current_condition}"
                )
                return False
            previous_repeat_cause = self.unit_peer_data.get(
                "overridden-patroni-restart-condition-repeat-cause", None
            )
            if previous_repeat_cause != repeat_cause:
                logger.error(
                    f"failure trying to override patroni restart condition to {new_condition}"
                    f"as it already overridden from {original_condition} to {current_condition}"
                    f"and repeat cause is not equal: {previous_repeat_cause} != {repeat_cause}"
                )
                return False
            # There repeat cause is equal
            self._patroni.update_patroni_restart_condition(new_condition)
            logger.debug(
                f"Patroni restart condition re-overridden to {new_condition} within repeat cause {repeat_cause}"
                f"(original restart condition reference is untouched and is {original_condition})"
            )
            return True
        self._patroni.update_patroni_restart_condition(new_condition)
        self.unit_peer_data["overridden-patroni-restart-condition"] = current_condition
        if repeat_cause is not None:
            self.unit_peer_data["overridden-patroni-restart-condition-repeat-cause"] = repeat_cause
        logger.debug(
            f"Patroni restart condition overridden from {current_condition} to {new_condition}"
            f"{' with repeat cause ' + repeat_cause if repeat_cause is not None else ''}"
        )
        return True

    def restore_patroni_restart_condition(self) -> None:
        """Restore Patroni systemd service restart condition that was before overriding.

        Will do nothing if not overridden. Executes only on current unit.
        """
        if "overridden-patroni-restart-condition" in self.unit_peer_data:
            original_condition = self.unit_peer_data["overridden-patroni-restart-condition"]
            self._patroni.update_patroni_restart_condition(original_condition)
            self.unit_peer_data.update({
                "overridden-patroni-restart-condition": "",
                "overridden-patroni-restart-condition-repeat-cause": "",
            })
            logger.debug(f"restored Patroni restart condition to {original_condition}")
        else:
            logger.warning("not restoring patroni restart condition as it's not overridden")

    def is_pitr_failed(self) -> tuple[bool, bool]:
        """Check if Patroni service failed to bootstrap cluster during point-in-time-recovery.

        Typically, this means that database service failed to reach point-in-time-recovery target or has been
        supplied with bad PITR parameter. Also, remembers last state and can provide info is it new event, or
        it belongs to previous action. Executes only on current unit.

        Returns:
            Tuple[bool, bool]:
                - Is patroni service failed to bootstrap cluster.
                - Is it new fail, that wasn't observed previously.
        """
        patroni_exceptions = []
        count = 0
        while len(patroni_exceptions) == 0 and count < 10:
            if count > 0:
                time.sleep(3)
            patroni_logs = self._patroni.patroni_logs(num_lines="all")
            patroni_exceptions = re.findall(
                r"^([0-9-:TZ]+).*patroni\.exceptions\.PatroniFatalException: Failed to bootstrap cluster$",
                patroni_logs,
                re.MULTILINE,
            )
            count += 1

        if len(patroni_exceptions) > 0:
            logger.debug("Failures to bootstrap cluster detected on Patroni service logs")
            old_pitr_fail_id = self.unit_peer_data.get("last_pitr_fail_id", None)
            self.unit_peer_data["last_pitr_fail_id"] = patroni_exceptions[-1]
            return True, patroni_exceptions[-1] != old_pitr_fail_id

        logger.debug("No failures detected on Patroni service logs")
        return False, False

    def log_pitr_last_transaction_time(self) -> None:
        """Log to user last completed transaction time acquired from postgresql logs."""
        postgresql_logs = self._patroni.last_postgresql_logs()
        log_time = re.findall(
            r"last completed transaction was at log time (.*)$",
            postgresql_logs,
            re.MULTILINE,
        )
        if len(log_time) > 0:
            logger.info(f"Last completed transaction was at {log_time[-1]}")
        else:
            logger.error("Can't tell last completed transaction time")

    def get_plugins(self) -> list[str]:
        """Return a list of installed plugins."""
        plugins = [
            "_".join(plugin.split("_")[1:-1])
            for plugin in self.config.plugin_keys()
            if self.config[plugin]
        ]
        plugins = [PLUGIN_OVERRIDES.get(plugin, plugin) for plugin in plugins]
        if "spi" in plugins:
            plugins.remove("spi")
            for ext in SPI_MODULE:
                plugins.append(ext)
        return plugins

    def get_ldap_parameters(self) -> dict:
        """Returns the LDAP configuration to use."""
        if not self.is_cluster_initialised:
            return {}
        if not self.is_ldap_charm_related:
            logger.debug("LDAP is not enabled")
            return {}

        data = self.ldap.get_relation_data()
        if data is None:
            return {}

        params = {
            "ldapbasedn": data.base_dn,
            "ldapbinddn": data.bind_dn,
            "ldapbindpasswd": data.bind_password,
            "ldaptls": data.starttls,
            "ldapurl": data.urls[0],
        }

        # LDAP authentication parameters that are exclusive to
        # one of the two supported modes (simple bind or search+bind)
        # must be put at the very end of the parameters string
        if self.config.ldap_search_filter is not None:
            params.update({
                "ldapsearchfilter": self.config.ldap_search_filter,
            })

        return params


if __name__ == "__main__":
    main(PostgresqlOperatorCharm)
