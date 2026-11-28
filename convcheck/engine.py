"""Deterministic replay of an instance under both collector versions.

Everything here is a pure function of the spec: no clock, no randomness, no
network.  The same spec always produces byte-identical JSON, which is what
makes the output replayable.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .spec import FieldSpec, InstanceSpec, Issue, RuleSpec, Spec, WireResolution
from .values import coerce, is_number, show, values_equal


# ---------------------------------------------------------------------------
# per-version snapshot


@dataclass(frozen=True)
class Reading:
    """How one field resolves for one instance under one collector version."""

    field_key: str
    wire: str
    version: str
    source: str  # "explicit" | "default" | "ignored_other_wire"
    value: Any
    config_key: str | None = None

    @property
    def present(self) -> bool:
        return self.value is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field_key,
            "wire": self.wire,
            "version": self.version,
            "source": self.source,
            "value": self.value,
            "config_key": self.config_key,
        }

    def source_note(self) -> str:
        if self.source == "explicit":
            return f"显式配置 {self.config_key!r}"
        if self.source == "default":
            return "内置默认值"
        if self.source == "ignored_other_wire":
            return f"配置了 {self.config_key!r},但本版不读取,回落到默认值"
        return self.source


@dataclass(frozen=True)
class AlertOutcome:
    rule_id: str
    status: str  # "fire" | "clear" | "unevaluable"
    value: Any
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule_id,
            "status": self.status,
            "value": self.value,
            "reason": self.reason,
        }

    def render(self) -> str:
        if self.status == "unevaluable":
            if self.reason == "missing":
                return "无法判定(值缺失)"
            return f"无法判定({self.reason})"
        return f"{self.status}(值={show(self.value)})"


@dataclass(frozen=True)
class Snapshot:
    version: str
    payload: dict[str, Any]
    readings: dict[str, Reading]
    alerts: dict[str, AlertOutcome]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "payload": _sorted_payload(self.payload),
            "readings": [self.readings[key].to_dict() for key in sorted(self.readings)],
            "alerts": [self.alerts[rule].to_dict() for rule in sorted(self.alerts)],
        }


def _sorted_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: payload[key] for key in sorted(payload)}


def resolve_reading(
    spec: Spec, instance: InstanceSpec, field_spec: FieldSpec, version: str
) -> Reading:
    wire = field_spec.wire(version)
    default = field_spec.default(version)
    config_key = spec.config_key_for(instance, field_spec, version)

    if config_key is not None:
        ok, value, _ = coerce(instance.config[config_key], field_spec.type)
        # Config values were type-checked during parsing.
        assert ok, "config value should have been validated during parsing"
        return Reading(
            field_key=field_spec.key,
            wire=wire,
            version=version,
            source="explicit",
            value=value,
            config_key=config_key,
        )

    other = spec.other_wire_key(instance, field_spec, version)
    if other is not None:
        return Reading(
            field_key=field_spec.key,
            wire=wire,
            version=version,
            source="ignored_other_wire",
            value=default,
            config_key=other,
        )

    return Reading(
        field_key=field_spec.key,
        wire=wire,
        version=version,
        source="default",
        value=default,
    )


def snapshot(spec: Spec, instance: InstanceSpec, version: str) -> Snapshot:
    readings: dict[str, Reading] = {}
    payload: dict[str, Any] = {}
    for field_spec in spec.fields:
        reading = resolve_reading(spec, instance, field_spec, version)
        readings[field_spec.key] = reading
        payload[reading.wire] = reading.value
    alerts = {rule.id: evaluate_rule(rule, readings[rule.field_key]) for rule in spec.rules}
    return Snapshot(version=version, payload=payload, readings=readings, alerts=alerts)


def evaluate_rule(rule: RuleSpec, reading: Reading) -> AlertOutcome:
    if not reading.present:
        return AlertOutcome(rule.id, "unevaluable", None, "missing")
    value = reading.value
    if rule.op == "==":
        passed = values_equal(value, rule.threshold)
    elif rule.op == "!=":
        passed = not values_equal(value, rule.threshold)
    else:
        if not is_number(value):
            return AlertOutcome(rule.id, "unevaluable", value, "非数值")
        if rule.op == ">":
            passed = value > rule.threshold
        elif rule.op == ">=":
            passed = value >= rule.threshold
        elif rule.op == "<":
            passed = value < rule.threshold
        else:  # "<="
            passed = value <= rule.threshold
    return AlertOutcome(rule.id, "fire" if passed else "clear", value)


# ---------------------------------------------------------------------------
# instance-level comparison


@dataclass(frozen=True)
class FieldDiff:
    field_key: str
    changed: bool
    old_reading: Reading
    new_reading: Reading
    cause: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field_key,
            "changed": self.changed,
            "cause": self.cause,
            "old": self.old_reading.to_dict(),
            "new": self.new_reading.to_dict(),
        }


@dataclass(frozen=True)
class RuleDiff:
    rule_id: str
    field_key: str
    old: AlertOutcome
    new: AlertOutcome
    same_decision: bool
    value_changed: bool
    cause: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule_id,
            "field": self.field_key,
            "same_decision": self.same_decision,
            "value_changed": self.value_changed,
            "cause": self.cause,
            "old": self.old.to_dict(),
            "new": self.new.to_dict(),
        }


@dataclass(frozen=True)
class WireChange:
    field_key: str
    wire_old: str
    wire_new: str
    old_value: Any
    new_value: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field_key,
            "old_wire": self.wire_old,
            "new_wire": self.wire_new,
            "old_value": self.old_value,
            "new_value": self.new_value,
        }


@dataclass(frozen=True)
class PollRun:
    poll: int
    version: str
    payload: dict[str, Any]
    alerts: dict[str, AlertOutcome]

    def to_dict(self) -> dict[str, Any]:
        return {
            "poll": self.poll,
            "version": self.version,
            "payload": _sorted_payload(self.payload),
            "alerts": [self.alerts[rule].to_dict() for rule in sorted(self.alerts)],
        }


@dataclass(frozen=True)
class InstanceRun:
    instance: InstanceSpec
    old_snapshot: Snapshot
    new_snapshot: Snapshot
    timeline: tuple[PollRun, ...]
    field_diffs: tuple[FieldDiff, ...]
    rule_diffs: tuple[RuleDiff, ...]
    wire_changes: tuple[WireChange, ...]
    switches_within_window: bool

    @property
    def first_new_poll(self) -> int | None:
        return self.instance.switch_poll if self.switches_within_window else None

    @property
    def last_old_poll(self) -> int | None:
        poll = self.instance.switch_poll - 1
        return poll if poll >= 1 else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.instance.id,
            "start": self.instance.start,
            "switch_poll": self.instance.switch_poll,
            "switches_within_window": self.switches_within_window,
            "first_new_poll": self.first_new_poll,
            "last_old_poll": self.last_old_poll,
            "timeline": [item.to_dict() for item in self.timeline],
            "before": self.old_snapshot.to_dict(),
            "after": self.new_snapshot.to_dict(),
            "field_diffs": [item.to_dict() for item in self.field_diffs],
            "rule_diffs": [item.to_dict() for item in self.rule_diffs],
            "wire_changes": [item.to_dict() for item in self.wire_changes],
        }


def diff_cause(field: FieldSpec, old: Reading, new: Reading) -> str | None:
    if old.source == "ignored_other_wire" or new.source == "ignored_other_wire":
        return "ignored_after_rename" if field.renamed else "config_not_honored"
    if readings_equal(old, new):
        return None
    if old.source == "default" and new.source == "default" and field.default_changed:
        return "default_changed"
    if old.present and new.present:
        return "value_differs"
    return "presence_differs"


def readings_equal(old: Reading, new: Reading) -> bool:
    if old.present != new.present:
        return False
    if not old.present:
        return True
    return values_equal(old.value, new.value)


def compute_wire_changes(spec: Spec, old: Snapshot, new: Snapshot) -> list[WireChange]:
    changes: list[WireChange] = []
    for field_spec in spec.fields:
        if not field_spec.renamed:
            continue
        changes.append(
            WireChange(
                field_key=field_spec.key,
                wire_old=field_spec.old_wire,
                wire_new=field_spec.new_wire,
                old_value=old.readings[field_spec.key].value,
                new_value=new.readings[field_spec.key].value,
            )
        )
    return changes


def compute_instance(spec: Spec, instance: InstanceSpec) -> InstanceRun:
    old_snapshot = snapshot(spec, instance, "old")
    new_snapshot = snapshot(spec, instance, "new")

    timeline: list[PollRun] = []
    for poll in range(1, spec.polls + 1):
        version = spec.instance_version_at(instance, poll)
        snap = old_snapshot if version == "old" else new_snapshot
        timeline.append(
            PollRun(poll=poll, version=version, payload=snap.payload, alerts=snap.alerts)
        )

    field_diffs = [
        FieldDiff(
            field_key=field_spec.key,
            changed=not readings_equal(
                old_snapshot.readings[field_spec.key], new_snapshot.readings[field_spec.key]
            ),
            old_reading=old_snapshot.readings[field_spec.key],
            new_reading=new_snapshot.readings[field_spec.key],
            cause=diff_cause(
                field_spec,
                old_snapshot.readings[field_spec.key],
                new_snapshot.readings[field_spec.key],
            ),
        )
        for field_spec in spec.fields
    ]

    rule_diffs = []
    for rule in spec.rules:
        field_spec = spec.field_by_key(rule.field_key)
        assert field_spec is not None
        old_outcome = old_snapshot.alerts[rule.id]
        new_outcome = new_snapshot.alerts[rule.id]
        same = old_outcome.status == new_outcome.status
        rule_diffs.append(
            RuleDiff(
                rule_id=rule.id,
                field_key=rule.field_key,
                old=old_outcome,
                new=new_outcome,
                same_decision=same,
                value_changed=not readings_equal(
                    old_snapshot.readings[rule.field_key], new_snapshot.readings[rule.field_key]
                ),
                cause=(
                    None
                    if same
                    else diff_cause(
                        field_spec,
                        old_snapshot.readings[rule.field_key],
                        new_snapshot.readings[rule.field_key],
                    )
                ),
            )
        )

    return InstanceRun(
        instance=instance,
        old_snapshot=old_snapshot,
        new_snapshot=new_snapshot,
        timeline=tuple(timeline),
        field_diffs=tuple(field_diffs),
        rule_diffs=tuple(rule_diffs),
        wire_changes=tuple(compute_wire_changes(spec, old_snapshot, new_snapshot)),
        switches_within_window=instance.switch_poll <= spec.polls,
    )


# ---------------------------------------------------------------------------
# aggregation


@dataclass(frozen=True)
class RuleVerdict:
    rule_id: str
    field_key: str
    verdict: str  # "comparable" | "comparable_via_mapping" | "not_comparable" | "unknown"
    requires_mapping: bool
    changed_instances: tuple[str, ...]
    flip_in_window: tuple[str, ...]
    new_only_changed: tuple[str, ...]
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule_id,
            "field": self.field_key,
            "verdict": self.verdict,
            "requires_mapping": self.requires_mapping,
            "changed_instances": list(self.changed_instances),
            "flip_in_window": list(self.flip_in_window),
            "new_only_changed": list(self.new_only_changed),
            "note": self.note,
        }


@dataclass(frozen=True)
class DefaultChangeReport:
    field_key: str
    type: str
    old_wire: str
    new_wire: str
    old_default: Any
    new_default: Any
    # Instances that will fall back to the *new* default after the switch.
    unconfigured_instances: tuple[str, ...]
    only_old_key: tuple[str, ...]
    only_new_key: tuple[str, ...]
    never_configured: tuple[str, ...]

    @property
    def all_configured(self) -> bool:
        return not self.unconfigured_instances

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field_key,
            "type": self.type,
            "old_wire": self.old_wire,
            "new_wire": self.new_wire,
            "old_default": self.old_default,
            "new_default": self.new_default,
            "unconfigured_instances": list(self.unconfigured_instances),
            "only_old_key": list(self.only_old_key),
            "only_new_key": list(self.only_new_key),
            "never_configured": list(self.never_configured),
            "all_configured": self.all_configured,
        }


@dataclass(frozen=True)
class ConfigKeyReport:
    instance_id: str
    config_key: str
    field_key: str
    honored_sides: tuple[str, ...]
    portable: bool
    suggestion: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance": self.instance_id,
            "config_key": self.config_key,
            "field": self.field_key,
            "honored_sides": list(self.honored_sides),
            "portable": self.portable,
            "suggestion": self.suggestion,
        }


@dataclass(frozen=True)
class MappingReport:
    field_key: str
    type: str
    old_wire: str
    new_wire: str
    old_default: Any
    new_default: Any
    default_changed: bool
    note: str | None
    config_key_to_use: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field_key,
            "type": self.type,
            "old_wire": self.old_wire,
            "new_wire": self.new_wire,
            "old_default": self.old_default,
            "new_default": self.new_default,
            "default_changed": self.default_changed,
            "note": self.note,
            "config_key_to_use": self.config_key_to_use,
        }


@dataclass(frozen=True)
class Result:
    spec: Spec
    issues: tuple[Issue, ...]
    runs: tuple[InstanceRun, ...]
    rule_verdicts: tuple[RuleVerdict, ...]
    default_changes: tuple[DefaultChangeReport, ...]
    config_keys: tuple[ConfigKeyReport, ...]
    mappings: tuple[MappingReport, ...]

    def run_for(self, instance_id: str) -> InstanceRun | None:
        for item in self.runs:
            if item.instance.id == instance_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_version": self.spec.old_version,
            "new_version": self.spec.new_version,
            "polls": self.spec.polls,
            "issues": [issue.to_dict() for issue in self.issues],
            "mappings": [item.to_dict() for item in self.mappings],
            "rule_verdicts": [item.to_dict() for item in self.rule_verdicts],
            "default_changes": [item.to_dict() for item in self.default_changes],
            "config_keys": [item.to_dict() for item in self.config_keys],
            "instances": [item.to_dict() for item in self.runs],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=False)


def build_rule_verdicts(spec: Spec, runs: tuple[InstanceRun, ...]) -> list[RuleVerdict]:
    verdicts: list[RuleVerdict] = []
    for rule in spec.rules:
        field_spec = spec.field_by_key(rule.field_key)
        assert field_spec is not None
        differing = tuple(
            run.instance.id
            for run in runs
            if not next(d for d in run.rule_diffs if d.rule_id == rule.id).same_decision
        )
        # An instance "flips" only if it starts old and crosses into new inside
        # the window; an instance that starts new never shows the before side.
        flip = tuple(
            run.instance.id
            for run in runs
            if run.switches_within_window
            and run.instance.start == "old"
            and run.instance.id in differing
        )
        new_only = tuple(
            run.instance.id
            for run in runs
            if run.instance.start == "new" and run.instance.id in differing
        )
        observed = [run for run in runs if run.switches_within_window]
        if not observed:
            verdict = "unknown"
            note = "验证窗口内没有任何实例切换到新版,转换后的告警无从观察"
        elif flip:
            verdict = "not_comparable"
            note = None
        elif field_spec.renamed:
            verdict = "comparable_via_mapping"
            note = (
                f"字段换名 {field_spec.old_wire} -> {field_spec.new_wire};"
                f"按规范名 {field_spec.key!r} 对齐后可比较"
            )
        else:
            verdict = "comparable"
            note = None
        verdicts.append(
            RuleVerdict(
                rule_id=rule.id,
                field_key=rule.field_key,
                verdict=verdict,
                requires_mapping=field_spec.renamed,
                changed_instances=differing,
                flip_in_window=flip,
                new_only_changed=new_only,
                note=note,
            )
        )
    return verdicts


def build_default_changes(spec: Spec) -> list[DefaultChangeReport]:
    reports: list[DefaultChangeReport] = []
    for field_spec in spec.fields:
        if not field_spec.default_changed:
            continue
        renamed = field_spec.old_wire != field_spec.new_wire
        unconfigured: list[str] = []
        only_old: list[str] = []
        only_new: list[str] = []
        never: list[str] = []
        for instance in spec.instances:
            has_old = field_spec.old_wire in instance.config
            has_new = field_spec.new_wire in instance.config
            if not has_new:
                # Will fall back to the new default after the switch.
                unconfigured.append(instance.id)
            if renamed and has_old and not has_new:
                only_old.append(instance.id)
            elif renamed and has_new and not has_old:
                only_new.append(instance.id)
            elif not has_old and not has_new:
                never.append(instance.id)
        reports.append(
            DefaultChangeReport(
                field_key=field_spec.key,
                type=field_spec.type,
                old_wire=field_spec.old_wire,
                new_wire=field_spec.new_wire,
                old_default=field_spec.old_default,
                new_default=field_spec.new_default,
                unconfigured_instances=tuple(unconfigured),
                only_old_key=tuple(only_old),
                only_new_key=tuple(only_new),
                never_configured=tuple(never),
            )
        )
    # Only a default change that will actually reach an instance (one with no
    # new-wire configuration) deserves its own report.
    return [report for report in reports if report.unconfigured_instances]


def _suggestion_for_key(
    spec: Spec, field_spec: FieldSpec, config_key: str, resolution: WireResolution
) -> str:
    if resolution.portable:
        return f"两版都接受 {config_key!r},可保留"
    honored = "、".join(spec.version_label(side) for side in sorted(resolution.sides))
    if config_key == field_spec.old_wire:
        return (
            f"只被 {honored} 读取;新版会忽略它并回落到默认 {show(field_spec.new_default)};"
            f"切换前请改用 {field_spec.new_wire!r}"
        )
    return (
        f"只被 {honored} 读取;旧版会忽略它并回落到默认 {show(field_spec.old_default)};"
        f"建议同时保留 {field_spec.old_wire!r} 直到全部切换完成"
    )


def build_config_keys(spec: Spec) -> list[ConfigKeyReport]:
    reports: list[ConfigKeyReport] = []
    for instance in spec.instances:
        for config_key in instance.config:
            resolution = spec.wire_index[config_key]
            field_spec = spec.field_by_key(resolution.field_key)
            assert field_spec is not None
            reports.append(
                ConfigKeyReport(
                    instance_id=instance.id,
                    config_key=config_key,
                    field_key=field_spec.key,
                    honored_sides=tuple(sorted(resolution.sides)),
                    portable=resolution.portable,
                    suggestion=_suggestion_for_key(spec, field_spec, config_key, resolution),
                )
            )
    return reports


def build_mappings(spec: Spec) -> list[MappingReport]:
    return [
        MappingReport(
            field_key=item.key,
            type=item.type,
            old_wire=item.old_wire,
            new_wire=item.new_wire,
            old_default=item.old_default,
            new_default=item.new_default,
            default_changed=item.default_changed,
            note=item.note,
            config_key_to_use=item.new_wire if item.renamed else item.old_wire,
        )
        for item in spec.fields
    ]


def compute(spec: Spec, issues: list[Issue] | None = None) -> Result:
    runs = tuple(compute_instance(spec, instance) for instance in spec.instances)
    return Result(
        spec=spec,
        issues=tuple(issues or ()),
        runs=runs,
        rule_verdicts=tuple(build_rule_verdicts(spec, runs)),
        default_changes=tuple(build_default_changes(spec)),
        config_keys=tuple(build_config_keys(spec)),
        mappings=tuple(build_mappings(spec)),
    )
