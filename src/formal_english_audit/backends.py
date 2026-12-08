from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
import json
import os

import httpx
from pydantic import ValidationError

from .annotations import BatchResponse, touches_protected, utf16_to_codepoint, validate_finding
from .config import Settings
from .protocol import CompactResponse, compact_inputs, decode_compact


def safe_failure(exc: Exception) -> str:
    # Backend response bodies and validation errors can contain private prose.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Backend HTTP {exc.response.status_code}; check endpoint capabilities and configuration"
    if isinstance(exc, httpx.TimeoutException):
        return "Backend request timed out"
    if isinstance(exc, httpx.ConnectError):
        return "Backend connection failed"
    if isinstance(exc, ValidationError):
        codes = sorted({e["type"] for e in exc.errors(include_input=False, include_url=False)})
        return "Structured response schema validation failed: " + ", ".join(codes)
    known = {
        "Finding offsets do not match immutable source text",
        "Finding must propose a change",
        "Unknown rule identifier",
        "Finding compliance does not match rule",
        "Finding refers to a disabled policy rule",
        "Finding cites a reference passage that was not supplied",
        "Missing, duplicated or unknown target IDs",
        "Truncated model response",
        "Configured model not advertised by endpoint",
        "ERRANT requires the errant extra and en_core_web_sm; run uv sync --extra errant",
    }
    if isinstance(exc, ValueError) and str(exc) in known:
        return str(exc)
    if isinstance(exc, (ValidationError, ValueError, KeyError, TypeError, json.JSONDecodeError)):
        return "Invalid structured response, source span, message IDs or policy classification"
    return f"Backend failure: {type(exc).__name__}"


class Backends:
    def __init__(self, settings: Settings, bundle: dict):
        self.settings, self.bundle = settings, bundle
        self.client = httpx.AsyncClient(
            timeout=settings.timeout, trust_env=False, follow_redirects=False
        )
        self.annotator = None

    async def close(self):
        await self.client.aclose()

    def headers(self):
        key = os.environ.get(self.settings.api_key_env, "") if self.settings.api_key_env else ""
        return {"Authorization": f"Bearer {key}"} if key else {}

    async def preflight(self) -> dict:
        response = await self.client.get(self.settings.endpoint + "/models", headers=self.headers())
        response.raise_for_status()
        ids = [m["id"] for m in response.json()["data"]]
        if self.settings.model not in ids:
            raise ValueError("Configured model not advertised by endpoint")
        versions = {
            "httpx": importlib.metadata.version("httpx"),
            "model": self.settings.model,
            "languagetool": "disabled",
            "errant": "disabled",
        }
        if self.settings.languagetool_url:
            lt = await self.client.post(
                self.settings.languagetool_url + "/v2/check",
                data={"text": "This is correct.", "language": "en-GB"},
            )
            lt.raise_for_status()
            versions["languagetool"] = lt.json().get("software", {}).get("version", "unknown")
        if self.settings.errant:
            if not importlib.util.find_spec("errant") or not importlib.util.find_spec(
                "en_core_web_sm"
            ):
                raise ValueError(
                    "ERRANT requires the errant extra and en_core_web_sm; run uv sync --extra errant"
                )
            import errant

            self.annotator = errant.load("en")
            versions["errant"] = importlib.metadata.version("errant")
            versions["spacy_model"] = importlib.metadata.version("en-core-web-sm")
        return versions

    async def scan(self, message: dict) -> list[dict]:
        if not self.settings.languagetool_url or not message["original"]:
            return []
        chars = list(message["original"])
        for span in message["protected"]:
            for i in range(span["start"], span["end"]):
                if chars[i] not in "\r\n":
                    chars[i] = " "
        masked = "".join(chars)
        response = await self.client.post(
            self.settings.languagetool_url + "/v2/check", data={"text": masked, "language": "en-GB"}
        )
        response.raise_for_status()
        result = []
        for item in response.json()["matches"]:
            start = utf16_to_codepoint(masked, item["offset"])
            end = utf16_to_codepoint(masked, item["offset"] + item["length"])
            candidate = {
                "start": start,
                "end": end,
                "text": message["original"][start:end],
                "replacements": [v["value"] for v in item.get("replacements", [])],
                "explanation": item["message"],
                "rule": item.get("rule", {}),
                "provenance": "languagetool",
            }
            if not touches_protected(candidate, message["protected"]):
                result.append(candidate)
        return result

    async def analyse(
        self,
        targets: list[dict],
        phase: str,
        previous: dict,
        record_attempt,
        on_result=None,
        on_failure=None,
    ) -> dict:
        if self.bundle.get("prompt_version") == "2.2.0":
            return await self.analyse_compact(
                targets,
                phase,
                previous,
                record_attempt,
                on_result,
                on_failure,
            )
        schema = BatchResponse.model_json_schema()
        user_data = {
            "phase": phase,
            "policy": self.bundle["policy"],
            "rulebook": self.bundle["taxonomy"]["rules"],
            "reference_catalogue": self.bundle.get("references", {}).get("sources", {}),
            "response_schema": schema,
            "targets": targets,
        }
        if phase == "verification":
            user_data["proposals"] = previous
        request = {
            "model": self.settings.model,
            "temperature": self.settings.temperature,
            "max_tokens": self.settings.max_tokens,
            "stream": False,
            "messages": [
                {"role": "system", "content": self.bundle["prompt"]},
                {
                    "role": "user",
                    "content": json.dumps(user_data, ensure_ascii=False, separators=(",", ":")),
                },
            ],
            **self.settings.extra_body,
        }
        if self.settings.response_format == "json_schema":
            request["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "audit", "schema": schema, "strict": True},
            }
        elif self.settings.response_format == "json_object":
            request["response_format"] = {"type": "json_object"}
        target_map = {t["message_id"]: t for t in targets}
        last = None
        for attempt in range(self.settings.retries + 1):
            try:
                response = await self.client.post(
                    self.settings.endpoint + "/chat/completions",
                    headers=self.headers(),
                    json=request,
                )
                response.raise_for_status()
                choice = response.json()["choices"][0]
                if choice.get("finish_reason") == "length":
                    raise ValueError("Truncated model response")
                content = choice["message"]["content"]
                parsed = BatchResponse.model_validate_json(content)
                ids = [m.message_id for m in parsed.messages]
                if len(ids) != len(target_map) or set(ids) != set(target_map):
                    raise ValueError("Missing, duplicated or unknown target IDs")
                result = {}
                for message in parsed.messages:
                    target = target_map[message.message_id]
                    findings = [
                        validate_finding(
                            target["original"],
                            f,
                            self.bundle["taxonomy"]["rules"],
                            self.bundle["policy"],
                            target.get("reference_excerpts", []),
                        )
                        for f in message.findings
                    ]
                    for f in findings:
                        f["provenance"] = [f"qwen:{phase}"]
                        if any(
                            c["start"] == f["start"]
                            and c["end"] == f["end"]
                            and f["replacement"] in c["replacements"]
                            for c in target.get("languagetool_candidates", [])
                        ):
                            f["provenance"].append("languagetool")
                    result[message.message_id] = findings
                record_attempt(phase, attempt + 1, "success", None)
                if on_result:
                    for key, findings in result.items():
                        on_result(key, findings)
                return result
            except (
                httpx.HTTPError,
                ValidationError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
            ) as exc:
                last = safe_failure(exc)
                record_attempt(phase, attempt + 1, "failed", last)
                if attempt < self.settings.retries:
                    await asyncio.sleep(min(2**attempt, 8))
                    request["messages"] = request["messages"][:2] + [
                        {
                            "role": "user",
                            "content": "The previous attempt failed validation: "
                            + last
                            + ". Recompute the complete JSON result: check exact original code-point spans, all IDs, rule IDs and compliance classes. source_citations may only copy document_id and passage_id from that target's reference_excerpts; use [] if no retrieved passage supports the finding. Supporting web references in the rulebook are attached automatically and must never be given invented passage numbers.",
                        }
                    ]
        raise RuntimeError(last)

    async def analyse_compact(
        self,
        targets,
        phase,
        previous,
        record_attempt,
        on_result=None,
        on_failure=None,
    ):
        pending, results, last = list(targets), {}, "Invalid structured response"
        schema = CompactResponse.model_json_schema()
        for attempt in range(self.settings.retries + 1):
            payload, available = compact_inputs(self.bundle, pending, phase, previous)
            request = {
                "model": self.settings.model,
                "temperature": self.settings.temperature,
                "max_tokens": self.settings.max_tokens,
                "stream": False,
                "messages": [
                    {"role": "system", "content": self.bundle["prompt"]},
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    },
                ],
                **self.settings.extra_body,
            }
            if self.settings.response_format == "json_schema":
                request["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "audit",
                        "schema": schema,
                        "strict": True,
                    },
                }
            elif self.settings.response_format == "json_object":
                request["response_format"] = {"type": "json_object"}
            if attempt:
                request["messages"].append(
                    {
                        "role": "user",
                        "content": "The previous attempt failed validation: "
                        + last
                        + ". Recheck exact original anchors and occurrence numbers; every edit must change text. "
                        "Return all requested IDs using the compact response schema and supplied reference IDs.",
                    }
                )
            try:
                response = await self.client.post(
                    self.settings.endpoint + "/chat/completions",
                    headers=self.headers(),
                    json=request,
                )
                response.raise_for_status()
                choice = response.json()["choices"][0]
                usage = response.json().get("usage", {})
                record_attempt(
                    phase,
                    attempt + 1,
                    "usage",
                    json.dumps(
                        {
                            "message_keys": [t["message_id"] for t in pending],
                            **{
                                k: usage[k]
                                for k in (
                                    "prompt_tokens",
                                    "completion_tokens",
                                    "total_tokens",
                                    "prompt_tokens_details",
                                )
                                if k in usage
                            },
                        }
                    ),
                )
                if choice.get("finish_reason") == "length":
                    record_attempt(phase, attempt + 1, "failed", "Truncated model response")
                    if len(pending) > 1:
                        middle = len(pending) // 2
                        for group in (pending[:middle], pending[middle:]):
                            results.update(
                                await self.analyse_compact(
                                    group,
                                    phase,
                                    previous,
                                    record_attempt,
                                    on_result,
                                    on_failure,
                                )
                            )
                        return results
                    raise ValueError("Truncated model response")
                data = json.loads(choice["message"]["content"])
                rows = data["messages"]
                ids = [row[0] for row in rows]
                if (
                    set(data) != {"messages"}
                    or len(ids) != len(pending)
                    or set(ids) != {t["message_id"] for t in pending}
                ):
                    raise ValueError("Missing, duplicated or unknown target IDs")
                rows_by_id = dict(zip(ids, rows, strict=True))
                retry = []
                for target in pending:
                    key = target["message_id"]
                    try:
                        parsed = decode_compact(
                            json.dumps({"messages": [rows_by_id[key]]}, ensure_ascii=False),
                            [target],
                            self.bundle["taxonomy"]["rules"],
                            available,
                        )
                        findings = [
                            validate_finding(
                                target["original"],
                                f,
                                self.bundle["taxonomy"]["rules"],
                                self.bundle["policy"],
                                target.get("reference_excerpts", []),
                            )
                            for f in parsed.messages[0].findings
                        ]
                        for finding in findings:
                            finding["provenance"] = [f"qwen:{phase}"]
                            finding["span_resolution"] = "exact_original_anchor_occurrence"
                            if any(
                                c["start"] == finding["start"]
                                and c["end"] == finding["end"]
                                and finding["replacement"] in c["replacements"]
                                for c in target["languagetool_candidates"]
                            ):
                                finding["provenance"].append("languagetool")
                        results[key] = findings
                        if on_result:
                            on_result(key, findings)
                    except (ValidationError, ValueError, KeyError, TypeError, IndexError) as exc:
                        last = safe_failure(exc)
                        retry.append(target)
                        record_attempt(
                            phase,
                            attempt + 1,
                            "failed",
                            json.dumps({"message_keys": [key], "reason": last}),
                        )
                accepted = [t["message_id"] for t in pending if t not in retry]
                if accepted:
                    record_attempt(
                        phase, attempt + 1, "success", json.dumps({"message_keys": accepted})
                    )
                pending = retry
                if not pending:
                    return results
            except (
                httpx.HTTPError,
                ValidationError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
            ) as exc:
                last = safe_failure(exc)
                record_attempt(phase, attempt + 1, "failed", last)
            if attempt < self.settings.retries:
                await asyncio.sleep(min(2**attempt, 8))
        if on_failure:
            for target in pending:
                on_failure(target["message_id"], last)
            return results
        raise RuntimeError(last)

    def align(self, original: str, corrected: str) -> list[dict]:
        if not self.annotator or original == corrected:
            return []
        source = self.annotator.parse(original)
        target = self.annotator.parse(corrected)
        return [
            {
                "type": e.type,
                "original_token_span": [e.o_start, e.o_end],
                "corrected_token_span": [e.c_start, e.c_end],
                "original": e.o_str,
                "correction": e.c_str,
            }
            for e in self.annotator.annotate(source, target)
        ]
