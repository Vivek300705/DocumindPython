# Documind for Python (unofficial sample)

A Python client for the [Documind](https://docs.documind.cloud/api-reference/introduction) document extraction API. One file, standard library only, Python 3.9 or later. Built from the public docs by Vivek Kumar Sulaniya. Not affiliated with Documind. The package `documind` on PyPI belongs to someone else and does something else.

It has not been run with a real key yet. See [What was checked](#what-was-checked).

```python
import os
from documind_cloud import Documind, final_results

documind = Documind(os.environ["DOCUMIND_API_KEY"])
schema = {
    "type": "object",
    "named_entities": {"invoice_number": {"type": "string"}, "total": {"type": "number"}},
    "required": ["invoice_number", "total"],
}

# One document
[document_id] = documind.upload("invoice.pdf")
answer = documind.extract(document_id, "advanced", schema, review_threshold=85)
if answer["needs_review"]:
    print(final_results(documind.wait_for_review(document_id)))
else:
    print(answer["results"])

# Many documents
ids = documind.upload("a.pdf", "b.pdf")
batch = documind.wait_for_batch(documind.start_batch(ids, "qwen-3-vl", schema))
for item in batch["items"]:
    print(item["status"], item["results"] if item["status"] == "completed" else item["error_message"])

print(documind.credits()["available_credits"])
```

## What it handles for you

- **No page is paid for twice.** Documind has no idempotency key, so after a lost answer or a 5xx an extraction or upload is not sent again. `latest(document_id)` shows whether it went through after all.
- **The price is chosen, not assumed.** Without a model Documind uses Advanced, its dearest mode at 15 credits a page. Here the mode must always be named.
- **Batches are waited for to the end.** The status turns `partial_failed` as soon as one item fails, even while others are still pending. The loop in the docs stops there. This one goes on until no item is pending.
- **Reviews.** `wait_for_review` returns the checked document. `final_results` picks the checked values, and raises `Rejected` for a rejected document, which can also be marked as reviewed.
- **Limits.** A 429 is waited for, up to a minute.

Waits end: after `max_wait` seconds they raise `StillWaiting` with the newest answer in `last`.

## What was checked

- `python -m unittest` runs against a local server. It passes on Python 3.12. The GitHub workflow is set up for 3.9, 3.12 and 3.14.
- The example above ran against the same kind of local server.
- On the real server only the error for a missing key was seen.
- Not known: how `latest` behaves right after a lost answer, and whether a failed extraction uses credits. The docs do not say it.
