# @contract reserve/v1
# @requires scenario: req.Key == 1 && req.Units == 1
# @ensures reply: result.Reserved
# @ensures debit: state.Stock == 2 && state.Debits == 1 && state.Linked
# @case REQ-1: old.Units == 0 => effects.Count == 1 && effects.Linked
# @case INV-1: old.Units == 1 => effects.Count == 0 && effects.Unchanged
def reserve(tx, key, units):
    if not tx.exists(key):
        tx.debit(key, units)
        tx.enqueue(key)
    # @assert staged: point.Debits == 1 && point.Rows == 1
    tx.checkpoint()
    return "reserved"
