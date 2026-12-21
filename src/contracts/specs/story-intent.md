# Reservation semantics

Start with three available units and no reservations. Keys A and B request 1, 2 or 4 units. A new accepted request decrements stock and emits one event. A shortage consumes no key. A repeat with identical units returns the original success without another mutation. A changed quantity on a reserved key conflicts. The other key is preserved.
