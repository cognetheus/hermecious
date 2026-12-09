"""The zero-egress transport for simulated auto-replies (P6.5, ADR-035). It performs no I/O of any kind.

It is constructed from the worker's validated settings (never from the production-shaped copy a test hands to the
fence) and refuses to exist in production or in a WhatsApp mode that talks to Meta. A static test pins that this
module imports nothing but `uuid` and the settings.
"""

import uuid

from app.core.settings import Settings


class AutoReplyTransportForbidden(RuntimeError):
    """The simulation transport was requested where a real conversation could exist."""


class SimulationTransport:
    """Satisfies `fence.Transport`. Answers `accepted` without sending anything anywhere."""

    def __init__(self, settings: Settings) -> None:
        if settings.environment == "production" or settings.whatsapp_mode in ("provider_test", "production"):
            raise AutoReplyTransportForbidden("simulation transport only")

    def submit(self, attempt_id: uuid.UUID) -> str:
        return "accepted"


class DisabledTransport:
    """Stands in while `HERMECIOUS_AUTO_REPLIES` is off: the job records `disabled` before any send step, so this is
    never called. If it ever were, it refuses."""

    def submit(self, attempt_id: uuid.UUID) -> str:
        raise AutoReplyTransportForbidden("auto-replies are off")
