"""Regression tests using Home Assistant and a local TCP matrix simulator."""
import asyncio
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant

from custom_components.gofanco_hdmi_matrix import api
from custom_components.gofanco_hdmi_matrix.coordinator import (
    GofancoMatrixDataUpdateCoordinator,
)
from custom_components.gofanco_hdmi_matrix.select import GofancoMatrixOutputSelect


class MatrixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = api.GofancoMatrixAPI("127.0.0.1")
        self.coordinator = GofancoMatrixDataUpdateCoordinator(
            HomeAssistant(directory.name), self.client, "Matrix"
        )
        self.entity = GofancoMatrixOutputSelect(self.coordinator, 1)
        self.enterContext(patch.object(api, "MIN_REQUEST_INTERVAL", 0))
        self.enterContext(patch.object(api, "POST_SWITCH_DELAY", 0))

    async def serve(self, handler):
        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        await self.enterAsyncContext(server)
        self.client.port = server.sockets[0].getsockname()[1]

    async def test_fragmented_json_without_eof_and_graceful_close(self):
        closed = asyncio.get_running_loop().create_future()

        async def handle(reader, writer):
            await reader.readuntil(b'{"param1":"1"}')
            writer.write(b'HTTP/1.1 200 OK\r\n\r\n{"namein1":"}\xc3')
            await asyncio.sleep(0.01)
            writer.write(b'\xa9","out1":"1"}')
            try:
                closed.set_result(await reader.read())
            except OSError as err:
                closed.set_exception(err)
            finally:
                writer.close()

        await self.serve(handle)
        status = await asyncio.wait_for(self.client.async_get_status(), 1)
        self.assertEqual(status, {"namein1": "}é", "out1": "1"})
        self.assertEqual(await asyncio.wait_for(closed, 1), b"")

    async def test_overlapping_poll_reuses_verification(self):
        self.coordinator.async_set_updated_data({"out1": "1"})
        sent = asyncio.Event()
        requests = []

        async def request(payload, content_type):
            requests.append(payload)
            sent.set()
            await asyncio.sleep(0)
            return {"out1": "2"}

        self.client._do_request = request
        command = asyncio.create_task(self.entity.async_select_option("Input 2"))
        await asyncio.wait_for(sent.wait(), 1)
        await self.coordinator.async_refresh()
        await command
        self.assertEqual(requests, ["out1=2", '{"param1":"1"}'])
        self.assertEqual(self.entity.current_option, "Input 2")

    async def test_backoff_preserves_state_and_recovers(self):
        self.client._do_request = AsyncMock(
            side_effect=[{"out1": "1"}, TimeoutError(), None, {}, OSError(), None,
                         {"out1": "2"}]
        )
        await self.coordinator.async_refresh()
        self.assertEqual(self.coordinator.update_interval, timedelta(minutes=5))
        with self.assertLogs(level="ERROR"):
            for minutes in [10, 20, 40, 60, 60]:
                await self.coordinator.async_refresh()
                self.assertFalse(self.entity.available)
                self.assertEqual(self.entity.current_option, "Input 1")
                self.assertEqual(self.coordinator.update_interval, timedelta(minutes=minutes))
        await self.coordinator.async_refresh()
        self.assertTrue(self.entity.available)
        self.assertEqual(self.entity.current_option, "Input 2")
        self.assertEqual(self.coordinator.update_interval, timedelta(minutes=5))

    async def test_failed_command_does_not_trigger_another_request(self):
        self.client._do_request = AsyncMock(side_effect=TimeoutError())
        with self.assertLogs(level="ERROR"):
            self.assertFalse(await self.coordinator.async_set_output(1, 2))
        self.client._do_request.assert_awaited_once()
        self.assertFalse(self.entity.available)

    async def test_shutdown_drains_cancelled_request(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def request(*args):
            started.set()
            await finish.wait()
            return {"out1": "1"}

        self.client._do_request = request
        poll = asyncio.create_task(self.client.async_get_status())
        await asyncio.wait_for(started.wait(), 1)
        poll.cancel()
        shutdown = asyncio.create_task(self.client.async_shutdown())
        await asyncio.sleep(0)
        self.assertFalse(shutdown.done())
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await poll
        await asyncio.wait_for(shutdown, 1)
        self.assertFalse(await self.client.async_test_connection())
