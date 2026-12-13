"""Approver registration: ``approval.approver.attach`` / ``.touch`` / ``.detach``.

A door that keeps no connection open between calls still has to count as an
approver of a session (``tools.approval_context.attached_approver``), and the
record it leaves is the one ``gateway.approval_registry`` keeps in the serving
profile's home. The principal and the profile are the caller's authenticated
identity, never a parameter: a client can only register itself, for a session it
can read, in the profile it is speaking to.
"""
from __future__ import annotations

from pydantic import Field

from tui_gateway.contracts.base import Result
from tui_gateway.contracts.canonical_sessions import CanonicalSessionParams
from tui_gateway.contracts.registry import canonical_method


class CanonicalApproverAttachParams(CanonicalSessionParams):
    # The lease the caller asks for. The registration lapses by itself, and an
    # expired one is no approver: the edit refusal comes back visibly.
    lease_s: float = Field(gt=0)


class CanonicalApproverTouchParams(CanonicalSessionParams):
    # Omitted: the lease the registration was made with.
    lease_s: float | None = None


class CanonicalApproverResult(Result):
    registered: bool
    session_id: str
    profile: str
    principal: str | None = None
    lease_s: float | None = None
    # Epoch seconds; the same clock as the table, so a client can refresh early.
    expires_at: float | None = None


canonical_method('approval.approver.attach', params=CanonicalApproverAttachParams,
                 result=CanonicalApproverResult,
                 doc="Register the calling principal as an approver of this session for lease_s "
                     "seconds, so an edit approval is asked instead of refused while no client is "
                     "attached. Attaching again replaces the caller's own record. Needs "
                     "session:approve; refusals: not_found, permission_denied, profile_mismatch, "
                     "invalid_params (lease_s must be positive).")
canonical_method('approval.approver.touch', params=CanonicalApproverTouchParams,
                 result=CanonicalApproverResult,
                 doc="Keep the calling principal's own registration alive because it called again. "
                     "A lease with more than half of itself left is not rewritten. registered is "
                     "false when nothing live was there to extend: a refresh never revives an "
                     "expired record, the caller attaches again. Needs session:approve.")
canonical_method('approval.approver.detach', params=CanonicalSessionParams,
                 result=CanonicalApproverResult,
                 doc="Withdraw the calling principal's own registration. registered says whether a "
                     "record was removed. Needs session:approve.")
