"""Golden-output comparison.

Expected output is recorded per instance and per poll, so a replay can be
checked against a previous run.  Payload comparison is exact by default (a
different key set is a finding, not noise); pass ``"exact": false`` inside a
poll to compare only the listed fields/rules.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .engine import InstanceRun, Result
from .spec import SpecError, parse_json_strict
from .values import json_type, show, values_equal


@dataclass(frozen=True)
class Mismatch:
    instance_id: str
    poll: int
    kind: str  # "payload_value" | "payload_missing" | "payload_extra" | "alert" | "poll_missing" | "poll_unknown"
    target: str
    expected: Any
    actual: Any

    def render(self) -> str:
        if self.kind == "payload_missing":
            return f"实例 {self.instance_id} 第 {self.poll} 轮:payload 缺少键 {self.target!r}(期望 {show(self.expected)})"
        if self.kind == "payload_extra":
            return f"实例 {self.instance_id} 第 {self.poll} 轮:payload 多出键 {self.target!r}={show(self.actual)}"
        if self.kind == "alert":
            return (
                f"实例 {self.instance_id} 第 {self.poll} 轮:规则 {self.target!r} "
                f"期望 {show(self.expected)},实际 {show(self.actual)}"
            )
        if self.kind == "poll_missing":
            return f"实例 {self.instance_id} 第 {self.poll} 轮:期望中有记录,实际回放窗口内不存在该轮"
        if self.kind == "poll_unknown":
            return f"实例 {self.instance_id} 第 {self.poll} 轮:期望记录超出回放窗口"
        return (
            f"实例 {self.instance_id} 第 {self.poll} 轮:{self.target!r} "
            f"期望 {show(self.expected)}({json_type(self.expected)}),"
            f"实际 {show(self.actual)}({json_type(self.actual)})"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance": self.instance_id,
            "poll": self.poll,
            "kind": self.kind,
            "target": self.target,
            "expected": self.expected,
            "actual": self.actual,
        }


def load_expected(text: str) -> dict[str, dict[int, dict[str, Any]]]:
    raw = parse_json_strict(text)
    if not isinstance(raw, dict):
        raise SpecError("期望输出顶层必须是对象: {实例 id: {轮询: {...}}}")
    result: dict[str, dict[int, dict[str, Any]]] = {}
    for instance_id, polls in raw.items():
        if not isinstance(instance_id, str) or not isinstance(polls, dict):
            raise SpecError(f"期望输出中实例 {instance_id!r} 的条目必须是 {轮询: 对象}")
        entry: dict[int, dict[str, Any]] = {}
        for poll_text, expectation in polls.items():
            try:
                poll = int(poll_text)
            except (TypeError, ValueError):
                raise SpecError(f"实例 {instance_id!r} 的轮询键 {poll_text!r} 必须是整数") from None
            if poll < 1:
                raise SpecError(f"实例 {instance_id!r} 的轮询键必须 >= 1")
            if not isinstance(expectation, dict):
                raise SpecError(f"实例 {instance_id!r} 第 {poll} 轮的期望必须是对象")
            entry[poll] = expectation
        result[instance_id] = entry
    return result


def compare_expected(
    spec_result: Result, expected: dict[str, dict[int, dict[str, Any]]]
) -> list[Mismatch]:
    mismatches: list[Mismatch] = []
    for instance_id, polls in expected.items():
        run = spec_result.run_for(instance_id)
        if run is None:
            mismatches.append(
                Mismatch(instance_id, 1, "poll_missing", "<instance>", instance_id, None)
            )
            continue
        for poll, expectation in polls.items():
            timeline_entry = next((item for item in run.timeline if item.poll == poll), None)
            if timeline_entry is None:
                mismatches.append(
                    Mismatch(instance_id, poll, "poll_unknown", "<poll>", poll, None)
                )
                continue
            _compare_poll(instance_id, poll, expectation, timeline_entry.payload, timeline_entry.alerts, mismatches)
    return mismatches


def _compare_poll(
    instance_id: str,
    poll: int,
    expectation: dict[str, Any],
    payload: dict[str, Any],
    alerts: dict[str, Any],
    mismatches: list[Mismatch],
) -> None:
    exact = expectation.get("exact", True)
    if not isinstance(exact, bool):
        exact = True

    if "payload" in expectation:
        expected_payload = expectation["payload"]
        if not isinstance(expected_payload, dict):
            raise SpecError(f"实例 {instance_id!r} 第 {poll} 轮的 payload 期望必须是对象")
        for key, want in expected_payload.items():
            if key not in payload:
                mismatches.append(Mismatch(instance_id, poll, "payload_missing", key, want, None))
            elif not values_equal(want, payload[key]):
                mismatches.append(Mismatch(instance_id, poll, "payload_value", key, want, payload[key]))
        if exact:
            for key in payload:
                if key not in expected_payload:
                    mismatches.append(
                        Mismatch(instance_id, poll, "payload_extra", key, None, payload[key])
                    )

    if "alerts" in expectation:
        expected_alerts = expectation["alerts"]
        if not isinstance(expected_alerts, dict):
            raise SpecError(f"实例 {instance_id!r} 第 {poll} 轮的 alerts 期望必须是对象")
        for rule_id, want in expected_alerts.items():
            actual = alerts.get(rule_id)
            if actual is None:
                mismatches.append(Mismatch(instance_id, poll, "alert", rule_id, want, "<no rule>"))
                continue
            want_status = want.get("status") if isinstance(want, dict) else want
            if not isinstance(want_status, str):
                raise SpecError(
                    f"实例 {instance_id!r} 第 {poll} 轮规则 {rule_id!r} 的期望必须是状态字符串或 {{'status': ...}}"
                )
            if want_status != actual.status:
                mismatches.append(
                    Mismatch(instance_id, poll, "alert", rule_id, want_status, actual.status)
                )
            elif isinstance(want, dict) and "value" in want and not values_equal(want["value"], actual.value):
                mismatches.append(
                    Mismatch(instance_id, poll, "alert", f"{rule_id}.value", want["value"], actual.value)
                )
        if exact:
            for rule_id in alerts:
                if rule_id not in expected_alerts:
                    mismatches.append(
                        Mismatch(instance_id, poll, "alert", rule_id, None, alerts[rule_id].status)
                    )
