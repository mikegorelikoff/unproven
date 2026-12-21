# Transactional outbox

On two sequential requests for one unit under key A, observe one debit linked to one persisted outbox row. Compare calls, transaction records and final SQLite state. A missing observation cannot establish an absent effect. Delivery outside the database is out of scope.
