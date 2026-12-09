"""Publisher interface (Home Assistant REST today; MQTT could be added).

The supervisor calls these methods from the event loop. They must never
block: implementations queue work and do it in their own task.
"""

from __future__ import annotations


class Publisher:
    enabled = False

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def set_config(self, cfg) -> None:
        pass

    def on_image(self, meta: dict) -> None:
        pass

    def on_navtex(self, message: dict) -> None:
        pass

    def on_status(self, summary: dict) -> None:
        pass

    def base_changed(self) -> None:
        """This app's address (for image links) became known or changed."""
        pass

    def status(self) -> dict:
        return {"enabled": False, "state": "off"}

    async def test(self) -> tuple[bool, str]:
        return False, "Home Assistant is not configured (set HA_URL and HA_TOKEN)."

    async def create_image_entity(self) -> tuple[bool, str]:
        return False, "Home Assistant is not configured (set HA_URL and HA_TOKEN)."


class NullPublisher(Publisher):
    pass
