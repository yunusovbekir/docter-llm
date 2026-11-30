"""Validate agent proposals before sending them to the changes store."""

import asyncio
from pathlib import Path

from backend.agent.changes import Error, Ok
from backend.git.patches import InvalidPatchError, validate_patch
from backend.persistence.changes import ChangeSetNotFoundError, ChangeStore
from docter_contract import ProposePatchOutput


class DbChangeSink:
    """Validate and atomically persist proposals for one session's agent run."""

    def __init__(
        self,
        store: ChangeStore,
        change_set_id: int,
        *,
        parent_change_id: int | None = None,
    ) -> None:
        self._store = store
        self._change_set_id = change_set_id
        self._parent_change_id = parent_change_id

    async def add(self, change: ProposePatchOutput) -> Ok | Error:
        """Persist a safe, applicable proposal or give the agent a retryable error."""
        async with self._store.open() as records:
            try:
                path = await records.proposal_path(self._change_set_id)
            except ChangeSetNotFoundError:
                return Error("The agent run's change set no longer exists.")
            if path is None:
                return Error("The proposal's session or project no longer exists.")
            try:
                validated = await asyncio.to_thread(validate_patch, Path(path), change)
            except InvalidPatchError as exc:
                return Error(exc.message)
            change_id = await records.add_proposal(
                self._change_set_id, change, validated, self._parent_change_id
            )
        return Ok(change_id=change_id)
