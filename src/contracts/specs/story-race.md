# Overlapping requests

E04-REQ-04. Run two overlapping requests for key A twice with independent resets.

E04-REQ-05. Correlate calls, phase barriers and committed writes. Expect one debit and one linked outbox row.

E04-REQ-06. A sequential control can establish retry behavior only. Withhold an overlap claim when the observations do not demonstrate overlap. Results are specific to the executed schedules.
