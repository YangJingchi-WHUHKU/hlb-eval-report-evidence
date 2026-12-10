import hashlib
import inspect
import json
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from harness_checkpoint import ROOT, append_event, atomic_bytes, canonicalize

REQUEST_HEADERS = {
    "content-type", "accept", "user-agent", "accept-encoding",
    "x-stainless-retry-count", "x-stainless-timeout", "x-stainless-lang",
    "x-stainless-package-version", "x-stainless-os", "x-stainless-arch",
    "x-stainless-runtime", "x-stainless-runtime-version",
}
RESPONSE_HEADERS = {"retry-after", "x-request-id", "x-should-retry", "content-type"}
SENSITIVE_HEADERS = {"authorization", "x-api-key", "api-key", "cookie", "proxy-authorization"}
SENSITIVE_METADATA = re.compile(r"secret|token|authorization|credential|password|cookie|api[_-]?key", re.I)
REDACTIONS = [
    (re.compile(r"(?i)\bBearer\s+[^\s,;]+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)(secret|token|authorization|credential|password|cookie|api[_-]?key)(\s*[=:]\s*)[^\s,;}]+"), r"\1\2[REDACTED]"),
    (re.compile(r"(?i)(https?://[^\s?]+)\?[^\s]*"), r"\1?[REDACTED]"),
]


class TraceIntegrityError(RuntimeError):
    pass


def wall_time():
    return datetime.now(timezone.utc).isoformat()


def mark_error(outcome, error, stage):
    outcome.update(error=error, errorStage=stage, errorObservedAt=wall_time())


def public_headers(headers, allowed):
    kept = {}
    excluded = []
    for name, value in headers.items():
        lower = name.lower()
        if lower in allowed and lower not in SENSITIVE_HEADERS:
            kept[lower] = str(value)
        else:
            excluded.append(lower)
    return {"values": kept, "excludedNames": sorted(excluded), "valuesExcluded": True}


def public_error(error):
    text = str(error)
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return {"errorType": type(error).__name__, "errorMessage": text[:16000]}


def redact_text(text):
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def validate_metadata(value):
    def visit(item):
        if isinstance(item, dict):
            return {key: visit(entry) for key, entry in item.items() if not forbidden_key(key)}
        if isinstance(item, list):
            return [visit(entry) for entry in item]
        if isinstance(item, str):
            return redact_text(item)
        return item

    def forbidden_key(key):
        if SENSITIVE_METADATA.search(str(key)):
            raise ValueError(f"Sensitive metadata key refused: {key}")
        return False

    return visit(canonicalize(value))


class RequestRecorder:
    def __init__(self, attempt_dir, metadata):
        self.attempt_dir = (ROOT / attempt_dir).resolve()
        self.attempt_dir.mkdir(parents=True, exist_ok=False)
        self.metadata = validate_metadata(metadata)
        self.path = self.attempt_dir / "events.jsonl"
        self.seq = 0
        self.call_seq = 0
        self.inflight = 0
        self.journal_failed = False
        self.lock = threading.RLock()
        self.attachments = {}
        self.hook_attachments = {}
        self.attached_targets = set()
        self.requestGuard = None

    def event(self, kind, **payload):
        with self.lock:
            if self.journal_failed:
                raise TraceIntegrityError("Attempt journal failed; start a new attempt, never continue silently")
            candidate = self.seq + 1
            event = {"seq": candidate, "kind": kind, "metadata": self.metadata, **payload}
            try:
                receipt = append_event(self.path, event)
            except BaseException:
                self.journal_failed = True
                raise
            self.seq = candidate
            return receipt

    def enter(self, traced):
        with self.lock:
            attachment = self.hook_attachments.get(id(traced))
            if attachment is None or attachment["traced"] is not traced:
                raise TraceIntegrityError("Unknown or restored transport hook")
            owner, attribute = attachment["target"], attachment["attribute"]
            current = inspect.getattr_static(owner, attribute, None)
            if current is not traced:
                raise TraceIntegrityError(json.dumps({
                    "error": "sender attachment changed", "attribute": attribute,
                    "expectedId": id(traced), "currentId": id(current),
                    "currentType": type(current).__name__, "ownerType": type(owner).__name__,
                }))
            self.inflight += 1
            self.call_seq += 1
            return self.call_seq

    def exit(self):
        with self.lock:
            self.inflight -= 1
            if self.inflight < 0:
                raise TraceIntegrityError("Negative in-flight transport count")

    def payload(self, directory, data):
        if not isinstance(data, bytes):
            raise TypeError("Only original response bytes belong in a transport blob")
        digest = hashlib.sha256(data).hexdigest()
        relative = Path(directory) / digest
        target = self.attempt_dir / relative
        with self.lock:
            if target.exists():
                stored = target.read_bytes()
                if len(stored) != len(data) or hashlib.sha256(stored).hexdigest() != digest:
                    raise TraceIntegrityError(f"Existing transport blob differs from its name: {relative}")
            else:
                atomic_bytes(target, data)
        return {"path": str(relative), "sha256": digest, "bytes": len(data), "readable": True}

    def record_outcome(self, outcome, start, clock):
        response = outcome.get("response")
        error = outcome.get("error")
        extra = {
            "status": "returned" if response is not None and error is None else "failed",
            "monotonicNs": clock - start,
            "call": outcome["call"],
            "timing": {
                "schema": "client-local-wallclock-v2",
                "requestStartedAt": outcome.get("requestStartedAt"),
                "requestStartedMonotonicNs": start,
                "rawResponseReturnedAt": outcome.get("rawResponseReturnedAt"),
                "responseBodyBytesReadAt": outcome.get("responseBodyBytesReadAt"),
                "errorObservedAt": outcome.get("errorObservedAt"),
                "traceObservedAt": wall_time(),
                "traceObservedMonotonicNs": clock,
                "bodyBytesReadObserved": outcome.get("responseBodyBytesReadAt") is not None,
                "scope": "Client-side call boundary. Non-stream HTTPX may read the body before sender return. These times are not header arrival, TTFT or token/chunk timing.",
                "headerOrNetworkChunkTimingObserved": False,
            },
            "traceComplete": (error is None or outcome.get("errorStage") == "sdk_send") and not outcome.get("incomplete"),
        }
        if response is not None:
            extra["httpStatus"] = response.status_code
            extra["responseHeaders"] = public_headers(response.headers, RESPONSE_HEADERS)
            if outcome.get("body") is not None:
                extra["responseBody"] = outcome["body"]
            elif stream_incomplete(outcome):
                extra["responseBody"] = {"readable": False, "reason": "stream:true", "completeTrace": False}
        else:
            extra["httpStatus"] = None
        if error is not None:
            extra.update(public_error(error))
            extra["errorStage"] = outcome.get("errorStage", "sdk_send")
        if outcome.get("incomplete"):
            extra["incompleteReason"] = outcome["incomplete"]
        return extra

    def observe(self, request, stream, outcome):
        try:
            data = request.content
        except Exception as error:
            body = {"readable": False, "reason": "request_content_error", **public_error(error)}
            outcome["incomplete"] = body["reason"]
        else:
            if stream:
                body = {"readable": False, "reason": "stream:true", "completeTrace": False}
                outcome["incomplete"] = "stream:true"
            else:
                body = self.payload("requests", data)
        request_event = {
            "method": request.method,
            "host": request.url.host,
            "path": request.url.path,
            "queryRecorded": False,
            "stream": stream,
            "requestHeaders": public_headers(request.headers, REQUEST_HEADERS),
            "requestBody": body,
        }
        request_event.update(self.record_outcome(outcome, outcome["start"], time.perf_counter_ns()))
        return self.event("http_attempt", **request_event)

    def log_failure(self, request, stream, outcome, original):
        try:
            self.observe(request, stream, outcome)
        except BaseException as trace_error:
            try:
                original.add_note("Transport trace also failed: " + type(trace_error).__name__)
            except Exception:
                pass

    def finish(self, request, stream, outcome):
        response = outcome["response"]
        if not stream:
            try:
                raw = response.read()
                outcome["responseBodyBytesReadAt"] = wall_time()
            except BaseException as error:
                mark_error(outcome, error, "response_body_read")
                self.log_failure(request, stream, outcome, error)
                raise
            try:
                outcome["body"] = self.payload("responses", raw)
            except BaseException as error:
                mark_error(outcome, error, "response_payload_store")
                self.log_failure(request, stream, outcome, error)
                raise
        try:
            self.observe(request, stream, outcome)
        except TraceIntegrityError:
            raise
        except BaseException as error:
            raise TraceIntegrityError("Transport trace write failed") from error

    async def finish_async(self, request, stream, outcome):
        response = outcome["response"]
        if not stream:
            try:
                raw = await response.aread()
                outcome["responseBodyBytesReadAt"] = wall_time()
            except BaseException as error:
                mark_error(outcome, error, "response_body_read")
                self.log_failure(request, stream, outcome, error)
                raise
            try:
                outcome["body"] = self.payload("responses", raw)
            except BaseException as error:
                mark_error(outcome, error, "response_payload_store")
                self.log_failure(request, stream, outcome, error)
                raise
        try:
            self.observe(request, stream, outcome)
        except TraceIntegrityError:
            raise
        except BaseException as error:
            raise TraceIntegrityError("Transport trace write failed") from error

    async def await_result(self, result, request, stream, outcome, call):
        try:
            try:
                outcome["response"] = await result
                outcome["rawResponseReturnedAt"] = wall_time()
            except BaseException as error:
                mark_error(outcome, error, "sdk_send")
                self.log_failure(request, stream, outcome, error)
                raise
            await self.finish_async(request, stream, outcome)
            return outcome["response"]
        finally:
            self.exit()

    def attach(self, client):
        target, attribute = client, "_send_request"
        if not callable(getattr(client, attribute, None)):
            if not callable(getattr(getattr(client, "_client", None), "send", None)):
                raise TypeError("Unsupported SDK transport: neither native _send_request nor HTTP client's send exists")
            target, attribute = client._client, "send"
        with self.lock:
            if id(target) in self.attached_targets:
                raise ValueError("Recorder already attached to this client's actual sender")
            original = getattr(target, attribute)
        recorder = self

        def traced(request, *, stream=False, **kwargs):
            call = recorder.enter(traced)
            outcome = {"response": None, "start": time.perf_counter_ns(), "requestStartedAt": wall_time(), "call": call}
            try:
                if recorder.requestGuard is not None:
                    recorder.requestGuard(request, stream=stream)
                result = original(request, stream=stream, **kwargs)
            except BaseException as error:
                mark_error(outcome, error, "sdk_send")
                recorder.log_failure(request, stream, outcome, error)
                recorder.exit()
                raise
            if inspect.isawaitable(result):
                return recorder.await_result(result, request, stream, outcome, call)
            try:
                outcome["response"] = result
                outcome["rawResponseReturnedAt"] = wall_time()
                recorder.finish(request, stream, outcome)
                return result
            finally:
                recorder.exit()

        with self.lock:
            if id(target) in self.attached_targets:
                raise ValueError("Recorder already attached to this client's actual sender")
            setattr(target, attribute, traced)
            attachment = {
                "attachmentId": uuid.uuid4().hex, "root": client,
                "original": original, "traced": traced,
                "target": target, "attribute": attribute,
            }
            self.attachments[id(attachment)] = attachment
            self.hook_attachments[id(traced)] = attachment
            self.attached_targets.add(id(target))
        return attachment

    def restore(self, client, attachment):
        with self.lock:
            if not isinstance(attachment, dict) or attachment.get("root") is not client:
                raise TraceIntegrityError("Restore must use the exact attachment and originating client")
            current = self.attachments.get(id(attachment))
            if current is not attachment or attachment.get("attribute") is None:
                raise TraceIntegrityError("Unknown or already restored sender attachment")
            target = attachment["target"]
            if inspect.getattr_static(target, attachment["attribute"], None) is not attachment["traced"]:
                raise TraceIntegrityError("Client send path changed or was not attached by this recorder")
            if self.inflight:
                raise TraceIntegrityError(f"Cannot restore while {self.inflight} traced calls are in flight")
            setattr(target, attachment["attribute"], attachment["original"])
            del self.attachments[id(attachment)]
            del self.hook_attachments[id(attachment["traced"])]
            self.attached_targets.remove(id(target))


def stream_incomplete(outcome):
    return outcome.get("incomplete") == "stream:true"


def event_rows(path):
    rows = []
    try:
        lines = Path(path).read_text().splitlines()
        for line in lines:
            if line:
                rows.append(json.loads(line))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise TraceIntegrityError(f"Event journal is not fully readable: {type(error).__name__}") from error
    if any(not isinstance(row, dict) or type(row.get("seq")) is not int or row["seq"] <= 0 for row in rows):
        raise TraceIntegrityError("Event journal contains an invalid sequence field")
    if [row["seq"] for row in rows] != list(range(1, len(rows) + 1)):
        raise TraceIntegrityError("Event journal sequence is not contiguous")
    return rows
