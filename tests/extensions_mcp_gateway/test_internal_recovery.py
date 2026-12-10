"""Regression coverage for provisioning and recovering internal MCP drivers."""
from __future__ import annotations

import asyncio
import socket
import unittest
from contextlib import suppress
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from qwenpaw.drivers.contracts import DriverCard
from qwenpaw.extensions.mcp_gateway.internal_connection import (
    _recover_internal_drivers,
    _reload_inactive_internal_driver,
    _schedule_internal_recovery,
    install_internal_connection,
)

BASE_URL = "http://higress-gateway.example.test/mcp-servers/"


def setup_driver():
    card = DriverCard(
        name="alarm",
        protocol="mcp",
        endpoint={"transport": "streamable_http", "url": BASE_URL + "alarm"},
    )
    store = SimpleNamespace(
        stored_path=AsyncMock(return_value="alarm.yaml"),
        load_path=AsyncMock(return_value=card),
        save=AsyncMock(),
    )
    manager = SimpleNamespace(
        _card_store=store,
        _lock=asyncio.Lock(),
        _handlers={},
        _build_and_init_handler=AsyncMock(),
        _shutdown_handler=AsyncMock(),
        shutdown_all=AsyncMock(),
    )
    settings = SimpleNamespace(
        internal_servers=("alarm",),
        internal_mcp_base_url=BASE_URL,
        per_user_url_prefixes=(BASE_URL,),
        internal_key="test-fixture-key",
    )
    return card, manager, settings


class InternalRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_recovers_after_temporary_dns_failure_without_saving_card(self):
        _, manager, settings = setup_driver()
        handler = object()
        manager._build_and_init_handler.side_effect = [
            socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
            handler,
        ]
        await asyncio.wait_for(
            _recover_internal_drivers(manager, settings, interval=0), timeout=1,
        )
        self.assertIs(manager._handlers["alarm"], handler)
        self.assertEqual(manager._build_and_init_handler.await_count, 2)
        manager._card_store.save.assert_not_awaited()

    async def test_leaves_existing_active_driver_alone(self):
        _, manager, settings = setup_driver()
        handler = object()
        manager._handlers["alarm"] = handler
        await _recover_internal_drivers(manager, settings, interval=0)
        self.assertIs(manager._handlers["alarm"], handler)
        manager._build_and_init_handler.assert_not_awaited()

    async def test_does_not_reenable_disabled_driver_or_connect_to_other_url(self):
        card, manager, settings = setup_driver()
        for updated in (
            replace(card, enabled=False),
            replace(card, endpoint={**card.endpoint, "url": BASE_URL + "other"}),
        ):
            manager._card_store.load_path.return_value = updated
            await _recover_internal_drivers(manager, settings, interval=0)
        self.assertEqual(manager._handlers, {})
        manager._build_and_init_handler.assert_not_awaited()

    async def test_does_not_publish_stale_handler_after_concurrent_edit_or_delete(self):
        card, manager, _ = setup_driver()
        handler = object()
        for edited in (replace(card, enabled=False), None):
            manager._card_store.stored_path.return_value = "alarm.yaml"
            manager._card_store.load_path.return_value = card

            async def build(_card):
                if edited is None:
                    manager._card_store.stored_path.return_value = None
                else:
                    manager._card_store.load_path.return_value = edited
                return handler

            manager._build_and_init_handler.side_effect = build
            self.assertFalse(await _reload_inactive_internal_driver(
                manager, "alarm", BASE_URL + "alarm",
            ))
            self.assertEqual(manager._handlers, {})
        manager._card_store.save.assert_not_awaited()
        self.assertEqual(manager._shutdown_handler.await_count, 2)

    async def test_cancels_retry_when_workspace_shuts_down(self):
        _, manager, settings = setup_driver()
        original_shutdown = manager.shutdown_all
        _schedule_internal_recovery(manager, settings)
        tasks = [t for t in asyncio.all_tasks() if t.get_name() == "zhiguan-internal-mcp-recovery"]
        self.assertEqual(len(tasks), 1)
        try:
            await manager.shutdown_all()
            self.assertTrue(tasks[0].cancelled())
            original_shutdown.assert_awaited_once()
        finally:
            tasks[0].cancel()
            with suppress(asyncio.CancelledError):
                await tasks[0]


class WorkspaceAutoProvisionTest(unittest.IsolatedAsyncioTestCase):
    async def start_workspaces(self, *, env=None, existing=None):
        from qwenpaw.app.mcp import config_service
        from qwenpaw.app.workspace import workspace

        default_env = {
            "QWENPAW_MCP_INTERNAL_KEY": "test-fixture-key",
            "QWENPAW_MCP_PER_USER_URL_PREFIXES": BASE_URL,
            "QWENPAW_MCP_INTERNAL_MCP_BASE_URL": BASE_URL,
            "QWENPAW_MCP_INTERNAL_AGENT_ID": "gateway",
            "QWENPAW_MCP_INTERNAL_SERVERS":
                "alarm,resource,inspection,order,cmdb-query,cmdb-edit",
            "QWENPAW_MCP_INTERNAL_POLICY": "allow",
        }
        ids = ("gateway", "query", "fault", "resource", "inspection", "order",
               "knowledge", "operator", "fde", "custom", "default")
        services = {
            agent_id: SimpleNamespace(
                list_clients=AsyncMock(return_value=(existing or {}).get(agent_id, [])),
                create_client=AsyncMock(),
                update_client=AsyncMock(),
                update_policy=AsyncMock(),
            )
            for agent_id in ids
        }
        managers = {agent_id: object() for agent_id in ids}
        original = AsyncMock(side_effect=lambda ws, _: managers[ws.agent_id])

        async def create_driver_service(ws, service):
            return await original(ws, service)

        schedule = Mock()
        factory = Mock(side_effect=lambda ws: services[ws.agent_id])
        with (
            patch.dict("os.environ", default_env | (env or {})),
            patch.object(workspace, "create_driver_service", create_driver_service),
            patch.object(config_service, "MCPConfigService", factory),
            patch(
                "qwenpaw.extensions.mcp_gateway.internal_connection._schedule_internal_recovery",
                schedule,
            ),
        ):
            self.assertTrue(install_internal_connection())
            for agent_id in ids:
                ws = SimpleNamespace(agent_id=agent_id)
                self.assertIs(await workspace.create_driver_service(ws, object()),
                              managers[agent_id])
        self.assertEqual(original.await_count, len(ids))
        created = {agent_id: {c.args[0] for c in svc.create_client.await_args_list}
                   for agent_id, svc in services.items() if svc.create_client.await_count}
        recovery = {agent_id: set(c.args[1].internal_servers)
                    for c in schedule.call_args_list for agent_id, manager in managers.items()
                    if c.args[0] is manager}
        return created, recovery, services, factory

    async def test_default_startup_reconciles_only_expected_workspaces(self):
        expected = {
            "gateway": {"alarm", "cmdb-edit", "cmdb-query", "inspection", "order", "resource"},
            "query": {"alarm", "cmdb-query", "resource"},
            "fault": {"alarm", "cmdb-query", "inspection", "resource"},
            "resource": {"cmdb-query", "resource"},
            "inspection": {"cmdb-query", "inspection"},
            "order": {"order"},
        }
        created, recovery, _, factory = await self.start_workspaces()
        self.assertEqual(created, expected)
        self.assertEqual(recovery, expected)
        self.assertEqual(factory.call_count, len(expected))

    async def test_preserves_existing_specialist_cards_and_policies(self):
        existing = {"query": [
            SimpleNamespace(key="alarm", url=BASE_URL + "alarm",
                            transport="streamable_http", enabled=False),
            SimpleNamespace(key="resource", url="https://manual.example.test/mcp",
                            transport="sse", enabled=True),
        ]}
        created, _, services, _ = await self.start_workspaces(existing=existing)
        self.assertEqual(created["query"], {"cmdb-query"})
        services["query"].update_client.assert_not_awaited()
        self.assertEqual([c.args[0] for c in services["query"].update_policy.await_args_list],
                         ["cmdb-query"])

    async def test_respects_server_subset_and_legacy_custom_target(self):
        expected = {"gateway": {"alarm"}, "query": {"alarm"}, "fault": {"alarm"}}
        created, recovery, _, _ = await self.start_workspaces(
            env={"QWENPAW_MCP_INTERNAL_SERVERS": "alarm"},
        )
        self.assertEqual(created, expected)
        self.assertEqual(recovery, expected)
        created, recovery, _, _ = await self.start_workspaces(env={
            "QWENPAW_MCP_INTERNAL_SERVERS": "alarm,order",
            "QWENPAW_MCP_INTERNAL_AGENT_ID": "custom",
        })
        self.assertEqual(created, {"custom": {"alarm", "order"}})
        self.assertEqual(recovery, created)

    async def test_no_provisioning_without_internal_auth_configuration(self):
        created, recovery, _, factory = await self.start_workspaces(
            env={"QWENPAW_MCP_INTERNAL_KEY": ""},
        )
        self.assertEqual((created, recovery), ({}, {}))
        factory.assert_not_called()
