"""An unofficial Python client for the Documind API. Standard library only."""

import json
import os
import random
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

__all__ = ["Documind", "DocumindError", "Rejected", "StillWaiting", "final_results"]

_BASIC = ("qwen-3-vl", "google-gemini-2.5-flash", "google-gemini-3-flash")
_MAX_WAIT = 60


class DocumindError(Exception):
    """status is the HTTP status, or None when there was no answer. body is the whole error answer."""

    def __init__(self, message, status=None, body=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.body = body
        self.retry_after = retry_after


class StillWaiting(DocumindError):
    """The wait took too long. last is the newest answer, so finished items are not lost."""

    def __init__(self, message, last):
        super().__init__(message)
        self.last = last


class Rejected(DocumindError):
    """A person rejected the document, so its results must not be used."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):  # urllib would send the key along to the new address
        return None


_open = build_opener(_NoRedirect).open


class Documind:
    def __init__(self, api_key, base_url="https://api.documind.cloud/api/v1", timeout=60, extract_timeout=600, max_retries=3):
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            raise ValueError("Documind needs an api_key without spaces or line breaks")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._extract_timeout = extract_timeout  # the answer only comes when the document has been read
        self._max_retries = max_retries

    def upload(self, *paths):
        """Uploads files and returns their document ids, in order. Every upload makes new documents."""
        if not paths:
            raise ValueError("Give at least one file")
        boundary, parts = uuid.uuid4().hex, []
        for path in paths:
            name = os.path.basename(path).replace('"', "%22").replace("\r", "").replace("\n", "")
            with open(path, "rb") as file:
                content = file.read()
            parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode(), content, b"\r\n"]
        parts.append(f"--{boundary}--\r\n".encode())
        ids = self._send("POST", "/upload", raw=b"".join(parts), content_type=f"multipart/form-data; boundary={boundary}", timeout=self._extract_timeout)
        if not isinstance(ids, list) or len(ids) != len(paths):
            raise DocumindError(f"Documind took {len(paths)} files and named {len(ids)} documents", 200, ids)
        return ids

    def extract(self, document_id, mode, schema=None, prompt=None, **options):
        """Reads one document and returns the answer. This costs credits for every page.

        mode is "qwen-3-vl" (2 a page), "google-gemini-2.5-flash" (4), "google-gemini-3-flash" (6), "vlm" (10) or
        "advanced" (15). Documind takes "advanced" when nothing is named, so it has to be named here.
        options: review_threshold, include_citations, agentic_ocr, confidence_instruction.
        """
        return self._send("POST", f"/extract/{_id(document_id)}", _request(mode, schema, prompt, options), timeout=self._extract_timeout)

    def latest(self, document_id):
        """The newest extraction of a document, or None. After a lost answer, look here before you pay again."""
        found = self._send("GET", "/data/extractions", query={"document_id": _id(document_id), "limit": 1})["items"]
        return found[0] if found else None

    def start_batch(self, document_ids, mode, schema=None, prompt=None, **options):
        """Starts extracting many documents and returns the batch id."""
        body = {"document_ids": [_id(d) for d in document_ids], "extraction_request": _request(mode, schema, prompt, options)}
        if not body["document_ids"]:
            raise ValueError("Give at least one document id")
        return self._send("POST", "/batch/extract", body)["batch_id"]

    def wait_for_batch(self, batch_id, interval=10, max_wait=1800):
        """Waits until no item is pending. Look at the status of each item: some can have failed."""

        def done():
            batch = self._send("GET", f"/batch/{_id(batch_id)}")
            # The status is "partial_failed" as soon as one item failed, even while others are still pending
            return batch, batch["status"] != "pending" and not any(item["status"] == "pending" for item in batch["items"])

        return _wait(done, interval, max_wait, f"Batch {batch_id} still has pending items")

    def wait_for_review(self, document_id, interval=10, max_wait=3600):
        """Waits until a person has checked the document and returns the extraction. Raises Rejected if they turned it down."""

        def done():
            extraction = self.latest(document_id)
            if extraction and extraction.get("is_rejected"):
                final_results(extraction)
            return extraction, bool(extraction) and (extraction["is_reviewed"] or not extraction["needs_review"])

        return _wait(done, interval, max_wait, f"Document {document_id} is not reviewed yet")

    def extractions(self, **filters):
        """Every extraction that fits, for example extractions(needs_review=True, created_after="2026-01-01")."""
        skip = 0
        while True:
            page = self._send("GET", "/data/extractions", query={"limit": 100, **filters, "skip": skip})
            yield from page["items"]
            skip += len(page["items"])
            if not page["items"] or skip >= page["total"]:
                return

    def extraction(self, extraction_id):
        return self._send("GET", f"/data/extractions/{_id(extraction_id)}")

    def suggest_schema(self, document_id):
        """A schema that Documind makes from the document."""
        return self._send("POST", f"/schema/{_id(document_id)}", timeout=self._extract_timeout)["schema"]

    def review(self, document_id, reviewed_results):
        """Saves the checked results."""
        self._send("PUT", f"/review/{_id(document_id)}", {"reviewed_results": reviewed_results})

    def reject(self, document_id, reason=None):
        """Marks a document as not to be used."""
        return self._send("POST", f"/review/{_id(document_id)}/reject", {"reason": reason} if reason else {})

    def credits(self):
        return self._send("GET", "/usage/credits")

    def _send(self, method, path, body=None, query=None, raw=None, content_type="application/json", timeout=None):
        if query:
            path += "?" + urlencode({name: str(value).lower() if isinstance(value, bool) else value for name, value in query.items() if value is not None})
        if body is not None:
            raw = json.dumps(body).encode()
        attempt = 0
        while True:
            try:
                return self._once(method, path, raw, content_type, timeout or self._timeout)
            except DocumindError as error:
                # A 429 was refused, so nothing happened. After any other failure an extraction may have used credits.
                retryable = error.status == 429 or (method == "GET" and (error.status is None or error.status >= 500))
                wait = max(2**attempt * random.uniform(0.75, 1), error.retry_after or 0)
                if not retryable or attempt >= self._max_retries or wait > _MAX_WAIT:
                    raise
            attempt += 1
            time.sleep(wait)

    def _once(self, method, path, raw, content_type, timeout):
        headers = {"X-API-Key": self._api_key, "Accept": "application/json", "User-Agent": "documind-python"}
        if raw is not None:
            headers["Content-Type"] = content_type
        request = Request(self._base_url + path, raw, headers, method=method)
        try:
            try:
                with _open(request, timeout=timeout) as response:
                    status, text, headers = response.status, response.read(), response.headers
            except HTTPError as response:
                with response:
                    status, text, headers = response.code, response.read(), response.headers
        except Exception as error:  # http.client raises its own errors when an answer breaks off
            note = "" if method == "GET" else ". It may have been carried out, so it was not sent again"
            raise DocumindError(f"No answer from Documind: {error!r}{note}") from error
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        if status < 300 and answer is not None:
            return answer
        after = headers.get("Retry-After") or ""
        raise DocumindError(_message(status, answer), status, answer if answer is not None else text, int(after) if after.isdigit() else None)


def final_results(extraction):
    """The results to use: the checked ones if a person checked them. Raises Rejected for a rejected document."""
    if extraction.get("is_rejected"):  # first, because a document can be both rejected and reviewed
        raise Rejected(f"The document was rejected: {extraction.get('rejection_reason') or 'no reason given'}", body=extraction)
    return extraction["reviewed_results"] if extraction.get("is_reviewed") and extraction.get("reviewed_results") else extraction["results"]


def _request(mode, schema, prompt, options):
    if mode not in (*_BASIC, "vlm", "advanced"):
        raise ValueError(f"mode must be one of {', '.join((*_BASIC, 'vlm', 'advanced'))}")
    if options.get("include_citations") and mode != "advanced":
        raise ValueError('Citations need the mode "advanced"')
    how = {"model": mode} if mode in _BASIC else {"extraction_mode": "vlm"} if mode == "vlm" else {}
    return {name: value for name, value in {"schema": schema, "prompt": prompt, **options, **how}.items() if value is not None}


def _id(value):
    return str(uuid.UUID(str(value)))  # a wrong id raises ValueError here


def _wait(done, interval, max_wait, message):
    end = time.monotonic() + max_wait
    while True:
        last, finished = done()
        if finished:
            return last
        if time.monotonic() + interval > end:
            raise StillWaiting(message, last)
        time.sleep(interval)


def _message(status, answer):
    detail = answer.get("detail") if isinstance(answer, dict) else None
    if isinstance(detail, list):  # a 422 names each wrong field
        detail = "; ".join(f"{'.'.join(map(str, d.get('loc', [])))}: {d.get('msg')}" for d in detail if isinstance(d, dict))
    return f"Documind answered {status}: {detail or 'something unexpected'}"
