"""Coordinate periodic polls and switch verification."""
import asyncio
import logging
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import GofancoMatrixAPI
from .const import MAX_UPDATE_INTERVAL, UPDATE_INTERVAL

_LOGGER = logging.getLogger(__name__)


class GofancoMatrixDataUpdateCoordinator(DataUpdateCoordinator):
    """Share a single routing snapshot across all four outputs."""

    def __init__(self, hass: HomeAssistant, api: GofancoMatrixAPI, name: str):
        self.api = api
        self._operation = asyncio.Lock()
        super().__init__(
            hass, _LOGGER, name=name, update_interval=timedelta(seconds=UPDATE_INTERVAL)
        )

    async def _fetch(self, request):
        """Back off on communication errors and reset on a valid reply."""
        try:
            status = await request
        except (OSError, ValueError) as err:
            self.update_interval = min(
                self.update_interval * 2, timedelta(seconds=MAX_UPDATE_INTERVAL)
            )
            raise UpdateFailed(f"Matrix request failed: {err or type(err).__name__}") from err
        self.update_interval = timedelta(seconds=UPDATE_INTERVAL)
        return status

    async def _async_update_data(self):
        """Reuse the result if a poll overlaps a command or another poll."""
        pending = self._operation.locked()
        async with self._operation:
            if pending and self.data is not None:
                if not self.last_update_success:
                    raise UpdateFailed("Previous matrix request failed")
                return self.data
            return await self._fetch(self.api.async_get_status())

    async def async_set_output(self, output: int, input_source: int) -> bool:
        """Publish the verification response without requesting another poll."""
        async with self._operation:
            try:
                status = await self._fetch(self.api.async_set_output(output, input_source))
            except UpdateFailed as err:
                self.async_set_update_error(err)
                return False
            self.async_set_updated_data(status)
            return str(status.get(f"out{output}")) == str(input_source)
