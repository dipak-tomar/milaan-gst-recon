# Evaluation

`make eval` regenerates everything below the marker.

**Read this first.** All data here is synthetic. The generator (`src/milaan/synth.py`) and the matching engine were
written by the same person, so the kinds of mistake in the data are ones the engine was designed with in mind, and
how often each occurs is an assumption. The numbers show that the engine does what it was built to do and how it
compares with a spreadsheet lookup on the same data. They do not predict accuracy on a real firm's books.

Thresholds were set while looking at seeds 1 to 5. The tables use seeds 101 to 120.

- **Claimed** pairs are claimed without anyone looking, so precision matters most there.
- **Review** pairs are shown to a person with the reason.
- **Missed** pairs are shown as two separate items, one in "chase" and one in "not in books".

<!-- generated -->

20 data sets of about 1,000 invoices over 4 months, 18,694 true pairs with credit available.

| | Pairs | Correct | Precision | Recall | Tax on wrong pairs |
|---|---|---|---|---|---|
| VLOOKUP on GSTIN + number | 14,316 | 14,104 | 0.9852 | 0.7545 | ₹4,578,324 |
| Milaan, claimed unattended | 16,341 | 16,337 | 0.9998 | 0.8739 | ₹23,580 |
| Milaan, sent to a person | 2,278 | 2,268 | 0.9956 | 0.1213 | ₹44,478 |

Claimed or put in front of a person: 0.9952 of true pairs.

| What went wrong in the books | True pairs | VLOOKUP | Claimed | Review | Missed |
|---|---|---|---|---|---|
| clean | 11584 | 11584 | 11578 | 0 | 6 |
| reformatted | 3008 | 1070 | 3008 | 0 | 0 |
| serial_only | 591 | 69 | 514 | 76 | 1 |
| typo | 594 | 0 | 0 | 584 | 10 |
| two_typos | 91 | 2 | 3 | 85 | 3 |
| rounded | 605 | 605 | 605 | 0 | 0 |
| wrong_amount | 540 | 0 | 0 | 540 | 0 |
| wrong_heads | 215 | 215 | 0 | 215 | 0 |
| other_state | 331 | 0 | 0 | 331 | 0 |
| gstin_typo | 200 | 0 | 0 | 200 | 0 |
| date_swapped | 88 | 88 | 78 | 10 | 0 |
| compound | 414 | 38 | 118 | 227 | 69 |
| late | 433 | 433 | 433 | 0 | 0 |

Engine time, one process, five runs each, on an Apple M1 Pro laptop that was also rendering video (the slowest runs show it):

| Books rows | GSTR-2B rows | Median | Range |
|---|---|---|---|
| 986 | 975 | 0.06 s | 0.05 to 0.08 s |
| 9,878 | 9,702 | 0.82 s | 0.63 to 1.28 s |
| 49,546 | 48,459 | 3.62 s | 3.39 to 10.77 s |
