from __future__ import annotations

from .agent_contracts import BlockPolicyInput, BlockPolicyOutput
from .politeness import block_reason


def deterministic_block_policy(data: BlockPolicyInput) -> BlockPolicyOutput:
    reason = block_reason(data.status, data.title, data.html)
    if reason is None and data.error:
        reason = block_reason(data.status, data.title, data.error)
    if reason is None:
        return BlockPolicyOutput(hard_stop=False, retryable=True, stop_retailer=False, reason=None)
    return BlockPolicyOutput(hard_stop=True, retryable=False, stop_retailer=True, reason=reason)
