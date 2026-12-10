"""Regression coverage for inactive internal MCP drivers at startup."""
from __future__ import annotations

import asyncio
import socket
import unittest
from contextlib import suppress
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from qwenpaw.drivers.contracts import DriverCard
from qwenpaw.extensions.mcp_gateway.internal_connection import (
    _recover_internal_drivers,
    _reload_inactive_internal_driver,
    _schedule_internal_recovery,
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
