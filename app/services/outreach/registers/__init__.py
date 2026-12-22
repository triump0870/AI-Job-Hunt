"""Official sponsor registers. Each source downloads (or reads a saved copy of) one government register and returns
(registered name, registration number) pairs; app.services.outreach.sponsors keeps the local copy in step."""
from __future__ import annotations

from app.services.outreach.registers.base import RegisterEntry, RegisterSource, RegisterUnavailable
from app.services.outreach.registers.ind_nl import IndNetherlands

SOURCES: dict[str, RegisterSource] = {"ind_nl": IndNetherlands()}

__all__ = ["SOURCES", "RegisterEntry", "RegisterSource", "RegisterUnavailable"]
