import json
from pathlib import Path


def transport_metrics(directory, rows):
    """Group HTTP retries without inventing logical calls or double-counting usage."""
    groups = []
    attempts = []
    orphans = []
    anomalies = []
    active = None
    for row in rows:
        if row.get("kind") != "http_attempt":
            continue
        seq = row.get("seq")
        retry = row.get("requestHeaders", {}).get("values", {}).get("x-stainless-retry-count")
        sha = (row.get("requestBody") or {}).get("sha256")
        reason = None
        if retry is None or not str(retry).isdigit():
            reason = "missing_retry_count" if retry is None else "invalid_retry_count"
        elif int(retry) == 0:
            active = len(groups)
            groups.append({"firstSeq": seq, "physicalSeqs": [], "requestSha256": sha})
        elif active is None:
            reason = "retry_before_first_attempt"
        else:
            group = groups[active]
            if int(retry) != len(group["physicalSeqs"]):
                reason = "retry_sequence_mismatch"
            elif sha != group["requestSha256"]:
                reason = "logical_call_request_mismatch"
        if reason:
            active = None
            orphans.append(seq)
            anomalies.append({"type": reason, "seq": seq})
        response = row.get("responseBody") or {}
        usage = None
        if response.get("readable"):
            body_path = (directory / "trace" / response.get("path", "missing")).resolve()
            try:
                if not body_path.is_relative_to((directory / "trace").resolve()):
                    raise ValueError("response path escapes the trace root")
                candidate = json.loads(body_path.read_text()).get("usage")
                if isinstance(candidate, dict):
                    usage = {"inputTokens": candidate.get("prompt_tokens"), "outputTokens": candidate.get("completion_tokens"), "reasoningTokens": (candidate.get("completion_tokens_details") or {}).get("reasoning_tokens")}
            except (OSError, ValueError, json.JSONDecodeError) as error:
                anomalies.append({"type": "response_body_unreadable", "seq": seq, "errorType": type(error).__name__})
        if active is not None:
            groups[active]["physicalSeqs"].append(seq)
        attempts.append({"seq": seq, "retryCount": retry, "groupIndex": active, "httpStatus": row.get("httpStatus"), "errorType": row.get("errorType"), "clientWallSeconds": row.get("monotonicNs", 0) / 1e9, "requestSha256": sha, "usage": usage})
    totals = {"inputTokens": 0, "outputTokens": 0}
    for index, call in enumerate(groups):
        observations = [row for row in attempts if row["groupIndex"] == index]
        successful = [row for row in observations if isinstance(row["httpStatus"], int) and 200 <= row["httpStatus"] < 300 and row["usage"]]
        if len(successful) > 1:
            anomalies.append({"type": "multiple_successful_usage_bodies", "firstSeq": call["firstSeq"]})
        call["usage"] = successful[0]["usage"] if len(successful) == 1 else None
        call["clientWallSeconds"] = sum(row["clientWallSeconds"] for row in observations)
        if call["usage"] is None:
            continue
        numeric = True
        for key in totals:
            value = call["usage"][key]
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
                anomalies.append({"type": "invalid_real_usage", "firstSeq": call["firstSeq"]})
                numeric = False
        if numeric:
            for key in totals:
                totals[key] += call["usage"][key]
            if call["clientWallSeconds"] > 0:
                call["wallClockOutputTokensPerSecond"] = call["usage"]["outputTokens"] / call["clientWallSeconds"]
    return {
        "scope": "Each physical HTTP attempt is retained. Usage is summed once per retry-count-0 logical call from its real successful 2xx body. Not TTFT/decode-only throughput.",
        "logicalCalls": groups, "physicalAttempts": attempts, "orphanPhysicalSeqs": orphans,
        "anomalies": anomalies, "physicalAttemptIntegrityValid": not orphans and not anomalies,
        "observedInputTokens": totals["inputTokens"], "observedOutputTokens": totals["outputTokens"],
    }


def required_delivery_status(receipt, required):
    if not isinstance(required, list) or not required:
        return "unknown"
    for item in required:
        if isinstance(item, str) and item:
            present = receipt.get("requiredOutputsPresent")
            if not isinstance(present, list):
                return "unknown"
            if Path(item).name not in present:
                return "missing"
            continue
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"]:
            return "unknown"
        if item.get("present") is False:
            return "missing"
        if item.get("present") is not True or not isinstance(item.get("bytes"), int) or isinstance(item.get("bytes"), bool) or item["bytes"] <= 0:
            return "unknown"
        suffix = Path(item["path"]).suffix
        if suffix in {".docx", ".xlsx", ".pptx"} and item.get("ooxmlReadable") is not True:
            return "missing" if item.get("ooxmlReadable") is False else "unknown"
        if item.get("ooxmlReadable") not in (True, None):
            return "unknown"
    return "delivered"


def required_delivery_missing(receipt, required):
    return required_delivery_status(receipt, required) == "missing"


def aa_failed_terminal(receipt, turn_evidence, cleanup, security, contiguous, history_recomputed=True):
    budget = None
    checks = {
        "nativeSessionReturnedWithoutEngineeringException": receipt.get("status") == "failed" and receipt.get("sessionReturned") is True and receipt.get("error") is None,
        "finishNotAccepted": receipt.get("finishedToolAccepted") is False and receipt.get("finishParams") is None,
        "requiredDeliveryMissing": required_delivery_status(receipt, receipt.get("expectedOutputs")) == "missing",
        "completeNativeTraceAndCleanup": receipt.get("traceVerified") is True and cleanup and contiguous and not receipt.get("serializationErrors") and not receipt.get("outputInspectionError"),
        "sandboxSecurityValidated": security,
        "judgeDisabled": receipt.get("judgeRequestsSent") == 0,
    }
    if isinstance(turn_evidence, dict):
        accepted = turn_evidence.get("acceptedAssistantTurns")
        maximum = turn_evidence.get("maxTurns")
        if isinstance(accepted, int) and not isinstance(accepted, bool) and isinstance(maximum, int) and not isinstance(maximum, bool):
            budget = maximum - accepted
            digest = turn_evidence.get("historySha256")
            checks["nativeHistoryFromClosedSession"] = history_recomputed and turn_evidence.get("source") == "stirrup.closed-session.full_msg_history" and isinstance(digest, str) and len(digest) == 64
            checks["nativeTurnBudgetUnchanged"] = budget == 0 and maximum == receipt.get("maxTurns")
        else:
            checks["nativeHistoryFromClosedSession"] = False
            checks["nativeTurnBudgetUnchanged"] = False
    else:
        checks["nativeHistoryFromClosedSession"] = False
        checks["nativeTurnBudgetUnchanged"] = False
    accepted = all(value is True for value in checks.values())
    return {"checks": checks, "accepted": accepted, "category": "B" if accepted else "D", "remainingNativeTurns": budget, "nativeStopReason": "native_turn_exhaustion" if budget == 0 else None}


def vals_failed_terminal(receipt, deliveries, contiguous):
    result = receipt.get("nativeResult") or {}
    reason = result.get("finish_reason")
    maximum = (receipt.get("profile") or {}).get("maxTurns")
    turns = result.get("turn_count")
    numbers = isinstance(turns, int) and not isinstance(turns, bool) and isinstance(maximum, int) and not isinstance(maximum, bool) and maximum > 0
    budget_valid = numbers and 0 < turns <= maximum and (reason != "max_turns_exceeded" or turns == maximum)
    checks = {
        "nativeStopNotExternalException": receipt.get("error") is None and reason in {"no_tool_calls", "max_turns_exceeded", "context_overflow"},
        "finishNotAccepted": reason != "finish_tool" and receipt.get("status") == "failed" and result.get("tool_metrics", {}).get("finish_called") is False,
        "requiredDeliveryMissing": required_delivery_status(receipt, deliveries) == "missing",
        "transportAndCleanup": receipt.get("completeTransportObserved") is True and receipt.get("containerCleanupVerified") is True and contiguous,
        "nativeFlagsConsistent": result.get("max_turns_exceeded") is (reason == "max_turns_exceeded") and result.get("context_overflow") is (reason == "context_overflow") and result.get("finished_cleanly") is (reason == "no_tool_calls"),
        "nativeHistoryAndBudget": budget_valid,
        "securityValidated": receipt.get("sandboxReady") is True and receipt.get("networkDisconnectedVerified") is True and receipt.get("documentsReadOnlyVerified") is True and receipt.get("outputWritableVerified") is True and receipt.get("timeoutBehaviorVerified") is True and receipt.get("forbiddenEnvironmentNamesPresent") == [],
        "judgeDisabled": receipt.get("judgeRequestsSent") == 0 and receipt.get("nativeOutputUsedForJudge") is False,
    }
    accepted = all(value is True for value in checks.values())
    return {"checks": checks, "accepted": accepted, "category": "B" if accepted else "D", "nativeStopReason": reason}


def first_http_attempt(rows):
    return next((row for row in rows if row.get("kind") == "http_attempt"), None)


def transport_complete(rows):
    http = [row for row in rows if row.get("kind") == "http_attempt"]
    return bool(http) and all(row.get("traceComplete") is True for row in http)
