"""API client for Gofanco HDMI Matrix."""
import asyncio
import json
import logging
from contextlib import suppress

_LOGGER = logging.getLogger(__name__)

MIN_REQUEST_INTERVAL = 2.0
POST_SWITCH_DELAY = 3.0
MAX_RESPONSE_BYTES = 65536


async def _read_response(reader: asyncio.StreamReader) -> dict | None:
    """Decode the first JSON object, with or without HTTP headers or EOF."""
    data = bytearray()
    decoder = json.JSONDecoder()
    while len(data) < MAX_RESPONSE_BYTES:
        chunk = await reader.read(min(4096, MAX_RESPONSE_BYTES - len(data)))
        if not chunk:
            # Some firmware sends only an acknowledgement for a switch.
            return None
        data.extend(chunk)
        start = data.find(b"{")
        if start < 0 or b"}" not in chunk:
            continue
        try:
            result, _ = decoder.raw_decode(data[start:].decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue  # A nested object or a quoted brace may end this chunk.
        return result
    raise ValueError("Matrix response exceeds size limit")


class GofancoMatrixAPI:
    """Serialize device requests and finish any active exchange on shutdown."""

    def __init__(self, host: str, port: int = 80):
        self.host = host
        self.port = port
        self._request_lock = asyncio.Lock()
        self._last_request_time = 0.0
        self._shutting_down = False

    async def async_shutdown(self) -> None:
        """Reject queued requests and wait for the active connection to close."""
        self._shutting_down = True
        async with self._request_lock:
            pass

    async def async_get_status(self) -> dict:
        """Fetch a usable routing snapshot."""
        status = await self._send_http09_request(
            '{"param1":"1"}', "application/json;charset=UTF-8"
        )
        if not status or not any(f"out{i}" in status for i in range(1, 5)):
            raise ValueError("Missing matrix output status")
        return status

    async def async_set_output(self, output: int, input_source: int) -> dict:
        """Send one command and return the verification snapshot."""
        await self._send_http09_request(
            f"out{output}={input_source}", "application/x-www-form-urlencoded"
        )
        await asyncio.sleep(POST_SWITCH_DELAY)
        return await self.async_get_status()

    async def _send_http09_request(self, payload: str, content_type: str) -> dict | None:
        """Keep the lock until the socket closes, even on caller cancellation."""
        async with self._request_lock:
            loop = asyncio.get_running_loop()
            delay = self._last_request_time + MIN_REQUEST_INTERVAL - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            if self._shutting_down:
                raise ConnectionError("Matrix client is stopping")

            task = asyncio.create_task(self._do_request(payload, content_type))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                with suppress(OSError, ValueError):
                    await asyncio.shield(task)
                raise
            finally:
                self._last_request_time = loop.time()

    async def _do_request(self, payload: str, content_type: str) -> dict | None:
        """Bound the whole exchange, including fragmented replies."""
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=10
        )
        try:
            request = (
                f"POST /inform.cgi HTTP/1.1\r\n"
                f"Host: {self.host}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n"
                f"\r\n{payload}"
            )
            writer.write(request.encode())
            await asyncio.wait_for(writer.drain(), timeout=2)
            return await asyncio.wait_for(_read_response(reader), timeout=5)
        finally:
            writer.close()
            with suppress(OSError):
                await asyncio.wait_for(writer.wait_closed(), timeout=2)

    async def async_test_connection(self) -> bool:
        """Test whether the device returns a routing snapshot."""
        try:
            await self.async_get_status()
        except (OSError, ValueError) as err:
            _LOGGER.debug("Matrix connection test failed: %s", err)
            return False
        return True
