"""Parsing and validation of the declarative spec.

The spec is the only input format.  It deliberately requires both an old and a
new definition for every field, plus an explicit ``default`` for both sides, so
that "what happens when nothing is configured" is always a stated decision.

Configuration keys are *wire names*: the strings the collector process itself
accepts.  The canonical ``key`` is a tool-side label used to line the two
versions up; it is not assumed to be readable by either collector.  This keeps
the interesting failure honest: a config written with the old name is simply
ignored by the new collector, which falls back to its default.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from typing import Any

from .values import TYPE_NAMES, coerce, show, values_equal

NUMERIC_OPS = frozenset({">", ">=", "<", "<="})
EQUALITY_OPS = frozenset({"==", "!="})
OPS = NUMERIC_OPS | EQUALITY_OPS
COMMON_SEVERITIES = frozenset({"info", "warning", "error", "critical"})

_TOP_KEYS = {"old_version", "new_version", "polls", "fields", "instances", "rules"}
_FIELD_KEYS = {"key", "type", "old", "new", "note"}
_SIDE_KEYS = {"wire", "default"}
_INSTANCE_KEYS = {"id", "start", "switch_poll", "config"}
_RULE_KEYS = {"id", "field", "op", "threshold", "severity", "message"}


class SpecError(Exception):
    """A structural problem that prevents parsing at all."""


@dataclass(frozen=True)
class Issue:
    level: str  # "error" | "warning"
    code: str
    message: str
    location: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "level": self.level,
            "code": self.code,
            "message": self.message,
            "location": self.location,
        }

    def render(self) -> str:
        prefix = "错误" if self.level == "error" else "警告"
        where = f" [{self.location}]" if self.location else ""
        return f"{prefix}{where}: {self.message}"


@dataclass(frozen=True)
class FieldSpec:
    key: str
    type: str
    old_wire: str
    new_wire: str
    old_default: Any
    new_default: Any
    note: str | None = None

    @property
    def renamed(self) -> bool:
        return self.old_wire != self.new_wire

    @property
    def default_changed(self) -> bool:
        return not values_equal(self.old_default, self.new_default)

    def wire(self, version: str) -> str:
        return self.old_wire if version == "old" else self.new_wire

    def default(self, version: str) -> Any:
        return self.old_default if version == "old" else self.new_default


@dataclass(frozen=True)
class WireResolution:
    """A wire name as accepted by a collector version."""

    wire: str
    field_key: str
    sides: frozenset[str]

    def honored_by(self, version: str) -> bool:
        return version in self.sides

    @property
    def portable(self) -> bool:
        return self.sides == frozenset({"old", "new"})


@dataclass(frozen=True)
class InstanceSpec:
    id: str
    start: str  # "old" | "new"
    switch_poll: int
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuleSpec:
    id: str
    field_key: str
    op: str
    threshold: Any
    severity: str = "warning"
    message: str | None = None


@dataclass(frozen=True)
class Spec:
    old_version: str
    new_version: str
    polls: int
    fields: tuple[FieldSpec, ...]
    instances: tuple[InstanceSpec, ...]
    rules: tuple[RuleSpec, ...]
    wire_index: dict[str, WireResolution]

    def field_by_key(self, key: str) -> FieldSpec | None:
        for item in self.fields:
            if item.key == key:
                return item
        return None

    def version_label(self, version: str) -> str:
        return self.old_version if version == "old" else self.new_version

    def instance_version_at(self, instance: InstanceSpec, poll: int) -> str:
        return "new" if poll >= instance.switch_poll else "old"

    def config_key_for(self, instance: InstanceSpec, field_spec: FieldSpec, version: str) -> str | None:
        """The key this version reads for a field, if present in the config."""
        wire = field_spec.wire(version)
        return wire if wire in instance.config else None

    def other_wire_key(self, instance: InstanceSpec, field_spec: FieldSpec, version: str) -> str | None:
        """The field's key for the *other* version, if that is what the config holds."""
        other = field_spec.wire("new" if version == "old" else "old")
        if other == field_spec.wire(version):
            return None
        return other if other in instance.config else None


def parse_json_strict(text: str) -> Any:
    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"重复的 JSON 键 {key!r};这会掩盖拼写错误或被覆盖的配置")
            result[key] = value
        return result

    try:
        return json.loads(text, object_pairs_hook=no_duplicates)
    except json.JSONDecodeError as exc:
        raise SpecError(
            f"JSON 解析失败(第 {exc.lineno} 行,第 {exc.colno} 列): {exc.msg}"
        ) from exc
    except ValueError as exc:
        raise SpecError(f"JSON 解析失败:{exc}") from exc


def load_spec(text: str) -> tuple[Spec | None, list[Issue]]:
    raw = parse_json_strict(text)
    if not isinstance(raw, dict):
        raise SpecError("spec 顶层必须是 JSON 对象")
    issues: list[Issue] = []
    _warn_unknown(raw, _TOP_KEYS, "spec", issues)

    old_version = _require_str(raw, "old_version", "spec", issues)
    new_version = _require_str(raw, "new_version", "spec", issues)
    if old_version is not None and new_version is not None and old_version == new_version:
        issues.append(
            Issue("error", "same_version", "old_version 与 new_version 不能相同", "spec")
        )
    polls = _require_int(raw, "polls", "spec", issues, minimum=1)

    fields_raw = _require_list(raw, "fields", "spec", issues)
    instances_raw = _require_list(raw, "instances", "spec", issues)
    rules_raw = _require_list(raw, "rules", "spec", issues)

    fields = _parse_fields(fields_raw, issues)
    if fields is not None and not fields:
        issues.append(Issue("error", "no_fields", "fields 不能为空", "fields"))
    if isinstance(rules_raw, list) and not rules_raw:
        issues.append(Issue("warning", "no_rules", "没有规则,无法评估告警可比性", "rules"))
    if isinstance(instances_raw, list) and not instances_raw:
        issues.append(Issue("error", "no_instances", "instances 不能为空", "instances"))

    wire_index = _build_wire_index(fields, issues) if fields is not None else None

    instances = (
        _parse_instances(instances_raw, fields, wire_index, polls, issues)
        if instances_raw is not None and fields is not None and wire_index is not None
        else None
    )
    rules = (
        _parse_rules(rules_raw, fields, issues)
        if rules_raw is not None and fields is not None
        else None
    )

    if any(issue.level == "error" for issue in issues):
        return None, issues

    assert old_version is not None and new_version is not None and polls is not None
    assert fields is not None and instances is not None and rules is not None
    assert wire_index is not None
    return (
        Spec(
            old_version=old_version,
            new_version=new_version,
            polls=polls,
            fields=tuple(fields),
            instances=tuple(instances),
            rules=tuple(rules),
            wire_index=wire_index,
        ),
        issues,
    )


# ---------------------------------------------------------------------------
# fields


def _parse_fields(raw: Any, issues: list[Issue]) -> list[FieldSpec] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        issues.append(Issue("error", "bad_type", "fields 必须是数组", "fields"))
        return None

    parsed: list[FieldSpec] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        loc = f"fields[{index}]"
        if not isinstance(item, dict):
            issues.append(Issue("error", "bad_type", "字段定义必须是对象", loc))
            continue
        _warn_unknown(item, _FIELD_KEYS, loc, issues)

        key = _require_str(item, "key", loc, issues)
        type_name = _require_str(item, "type", loc, issues)
        if type_name is not None and type_name not in TYPE_NAMES:
            issues.append(
                Issue(
                    "error",
                    "bad_type_name",
                    f"未知字段类型 {type_name!r};允许: {', '.join(TYPE_NAMES)}",
                    loc,
                )
            )
            type_name = None

        old = _parse_side(item.get("old"), f"{loc}.old", issues)
        new = _parse_side(item.get("new"), f"{loc}.new", issues)
        if old is None or new is None:
            continue
        old_wire, old_default = old
        new_wire, new_default = new

        note = item.get("note")
        if note is not None and not isinstance(note, str):
            issues.append(Issue("error", "bad_type", "note 必须是字符串", f"{loc}.note"))
            note = None

        if key is None or type_name is None:
            continue
        if key in seen:
            issues.append(Issue("error", "duplicate_key", f"字段规范名 {key!r} 重复", loc))
            continue
        seen.add(key)

        for version, wire, default in (("old", old_wire, old_default), ("new", new_wire, new_default)):
            ok, coerced, error = coerce(default, type_name)
            if not ok:
                issues.append(
                    Issue(
                        "error",
                        "bad_default",
                        f"字段 {key!r} 的 {version} 默认值 {show(default)} 不符合类型 {type_name}:{error}",
                        f"{loc}.{version}.default",
                    )
                )
            elif default is not None and type(coerced) is not type(default) and not (
                type_name == "number" and isinstance(default, int)
            ):
                # integer field: bools are rejected by coerce; int is exact.
                issues.append(
                    Issue(
                        "error",
                        "bad_default",
                        f"字段 {key!r} 的 {version} 默认值 {show(default)} 不符合类型 {type_name}",
                        f"{loc}.{version}.default",
                    )
                )

        parsed.append(
            FieldSpec(
                key=key,
                type=type_name,
                old_wire=old_wire,
                new_wire=new_wire,
                old_default=old_default,
                new_default=new_default,
                note=note,
            )
        )
    return parsed


def _parse_side(raw: Any, loc: str, issues: list[Issue]) -> tuple[str, Any] | None:
    if not isinstance(raw, dict):
        issues.append(
            Issue("error", "bad_side", "字段的 old/new 必须是含 wire 与 default 的对象", loc)
        )
        return None
    _warn_unknown(raw, _SIDE_KEYS, loc, issues)
    wire = _require_str(raw, "wire", loc, issues)
    if "default" not in raw:
        issues.append(Issue("error", "missing_default", "必须显式写出 default(可以为 null)", loc))
        return None
    default = raw["default"]
    if wire is None:
        return None
    return wire, default


def _build_wire_index(
    fields: list[FieldSpec], issues: list[Issue]
) -> dict[str, WireResolution]:
    claims: dict[str, list[tuple[str, str]]] = {}
    for item in fields:
        claims.setdefault(item.old_wire, []).append((item.key, "old"))
        claims.setdefault(item.new_wire, []).append((item.key, "new"))

    index: dict[str, WireResolution] = {}
    for wire, entries in claims.items():
        field_keys = sorted({field_key for field_key, _ in entries})
        if len(field_keys) > 1:
            issues.append(
                Issue(
                    "error",
                    "ambiguous_wire",
                    f"wire 名 {wire!r} 同时属于多个字段 {field_keys};实例配置无法判断它写给谁",
                    "fields",
                )
            )
            continue
        index[wire] = WireResolution(
            wire=wire,
            field_key=field_keys[0],
            sides=frozenset(side for _, side in entries),
        )
    return index


# ---------------------------------------------------------------------------
# instances


def _parse_instances(
    raw: Any,
    fields: list[FieldSpec],
    wire_index: dict[str, WireResolution],
    polls: int | None,
    issues: list[Issue],
) -> list[InstanceSpec] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        issues.append(Issue("error", "bad_type", "instances 必须是数组", "instances"))
        return None

    field_by_key = {item.key: item for item in fields}
    candidates = sorted(wire_index)
    parsed: list[InstanceSpec] = []
    seen_ids: set[str] = set()

    for index, item in enumerate(raw):
        loc = f"instances[{index}]"
        if not isinstance(item, dict):
            issues.append(Issue("error", "bad_type", "实例必须是对象", loc))
            continue
        _warn_unknown(item, _INSTANCE_KEYS, loc, issues)

        instance_id = _require_str(item, "id", loc, issues)
        start = _require_str(item, "start", loc, issues, choices={"old", "new"})
        switch_poll = _parse_switch_poll(start, item.get("switch_poll"), polls, loc, issues)

        config = item.get("config", {})
        if not isinstance(config, dict):
            issues.append(
                Issue("error", "bad_config", "config 必须是对象(键为采集进程接受的 wire 名)", loc)
            )
            config = {}

        if instance_id is None or start is None or switch_poll is None:
            continue
        if instance_id in seen_ids:
            issues.append(Issue("error", "duplicate_instance", f"实例 id {instance_id!r} 重复", loc))
            continue
        seen_ids.add(instance_id)

        valid_config: dict[str, Any] = {}
        claimed: dict[str, list[str]] = {}
        for cfg_key, cfg_value in config.items():
            if not isinstance(cfg_key, str):
                issues.append(Issue("error", "bad_config_key", "config 的键必须是字符串", loc))
                continue
            resolution = wire_index.get(cfg_key)
            if resolution is None:
                suggestion = _suggest(cfg_key, candidates)
                extra = f";是否想用 {', '.join(suggestion)}?" if suggestion else ""
                issues.append(
                    Issue(
                        "error",
                        "unknown_config_key",
                        f"实例 {instance_id!r} 配置了未知 wire 名 {cfg_key!r}{extra}",
                        f"{loc}.config",
                    )
                )
                continue
            field_spec = field_by_key[resolution.field_key]
            ok, _, error = coerce(cfg_value, field_spec.type)
            if not ok:
                issues.append(
                    Issue(
                        "error",
                        "invalid_config_value",
                        f"实例 {instance_id!r} 的 {cfg_key!r}={show(cfg_value)} 不符合字段 "
                        f"{field_spec.key!r} 类型 {field_spec.type}:{error}",
                        f"{loc}.config.{cfg_key}",
                    )
                )
                continue
            claimed.setdefault(field_spec.key, []).append(cfg_key)
            valid_config[cfg_key] = cfg_value

        # Two wire names for one field are legal only across versions (old key
        # + new key).  If they disagree, the instance changes behaviour at the
        # switch even though nobody edited anything.
        for field_key, keys in claimed.items():
            if len(keys) > 1:
                values = [valid_config[key] for key in keys]
                if any(not values_equal(values[0], value) for value in values[1:]):
                    issues.append(
                        Issue(
                            "warning",
                            "dual_write_mismatch",
                            f"实例 {instance_id!r} 用 {keys} 同时配置字段 {field_key!r},但取值不同 "
                            f"{ {key: show(valid_config[key]) for key in keys} };切换版本时行为会跳变",
                            f"{loc}.config",
                        )
                    )

        parsed.append(
            InstanceSpec(
                id=instance_id,
                start=start,
                switch_poll=switch_poll,
                config=dict(valid_config),
            )
        )
    return parsed


def _parse_switch_poll(
    start: str | None,
    value: Any,
    polls: int | None,
    loc: str,
    issues: list[Issue],
) -> int | None:
    if start is None:
        return None
    if value is None:
        if start == "new":
            return 1
        issues.append(
            Issue(
                "error",
                "missing_switch_poll",
                "start=old 的实例必须给出 switch_poll(第一次运行新版的轮询序号)",
                loc,
            )
        )
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        issues.append(
            Issue("error", "bad_switch_poll", "switch_poll 必须是整数(轮询从 1 开始计数)", loc)
        )
        return None
    if value < 1:
        issues.append(Issue("error", "bad_switch_poll", "switch_poll 必须 >= 1", loc))
        return None
    if start == "new" and value != 1:
        issues.append(
            Issue("error", "bad_switch_poll", "start=new 的实例 switch_poll 只能是 1", loc)
        )
        return None
    if start == "old" and value < 2:
        issues.append(
            Issue(
                "error",
                "bad_switch_poll",
                "start=old 的实例 switch_poll 必须 >= 2(否则请写 start=new)",
                loc,
            )
        )
        return None
    if polls is not None and value > polls:
        issues.append(
            Issue(
                "warning",
                "never_switches",
                f"switch_poll={value} 超出验证窗口 polls={polls};该实例始终运行旧版",
                loc,
            )
        )
    return value


# ---------------------------------------------------------------------------
# rules


def _parse_rules(
    raw: Any, fields: list[FieldSpec], issues: list[Issue]
) -> list[RuleSpec] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        issues.append(Issue("error", "bad_type", "rules 必须是数组", "rules"))
        return None

    field_by_key = {item.key: item for item in fields}
    parsed: list[RuleSpec] = []
    seen_ids: set[str] = set()

    for index, item in enumerate(raw):
        loc = f"rules[{index}]"
        if not isinstance(item, dict):
            issues.append(Issue("error", "bad_type", "规则必须是对象", loc))
            continue
        _warn_unknown(item, _RULE_KEYS, loc, issues)

        rule_id = _require_str(item, "id", loc, issues)
        field_key = _require_str(item, "field", loc, issues)
        op = _require_str(item, "op", loc, issues, choices=set(OPS))
        if "threshold" not in item:
            issues.append(Issue("error", "missing_field", "规则缺少 threshold", loc))
            continue
        threshold = item["threshold"]
        severity = item.get("severity", "warning")
        if not isinstance(severity, str):
            issues.append(Issue("error", "bad_type", "severity 必须是字符串", f"{loc}.severity"))
            continue
        message = item.get("message")
        if message is not None and not isinstance(message, str):
            issues.append(Issue("error", "bad_type", "message 必须是字符串", f"{loc}.message"))
            message = None

        if field_key is not None and field_key not in field_by_key:
            suggestion = _suggest(field_key, sorted(field_by_key))
            extra = f";是否想用 {', '.join(suggestion)}?" if suggestion else ""
            issues.append(
                Issue("error", "unknown_rule_field", f"引用了未知字段 {field_key!r}{extra}", loc)
            )
            field_key = None
        if field_key is None or op is None or rule_id is None:
            continue
        field_spec = field_by_key[field_key]

        if severity not in COMMON_SEVERITIES:
            issues.append(
                Issue(
                    "warning",
                    "unusual_severity",
                    f"规则 {rule_id!r} 的 severity={severity!r} 不在常见取值 "
                    f"{sorted(COMMON_SEVERITIES)} 内",
                    loc,
                )
            )

        threshold_ok = _check_threshold(field_spec, op, threshold, loc, issues)
        if not threshold_ok:
            continue

        if rule_id in seen_ids:
            issues.append(Issue("error", "duplicate_rule", f"规则 id {rule_id!r} 重复", loc))
            continue
        seen_ids.add(rule_id)

        parsed.append(
            RuleSpec(
                id=rule_id,
                field_key=field_key,
                op=op,
                threshold=threshold,
                severity=severity,
                message=message,
            )
        )
    return parsed


def _check_threshold(
    field_spec: FieldSpec, op: str, threshold: Any, loc: str, issues: list[Issue]
) -> bool:
    if field_spec.type in {"integer", "number"}:
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            issues.append(
                Issue(
                    "error",
                    "bad_threshold",
                    f"threshold={show(threshold)} 必须是数字,字段 {field_spec.key!r} 类型为 {field_spec.type}",
                    loc,
                )
            )
            return False
        return True
    if op in NUMERIC_OPS:
        issues.append(
            Issue(
                "error",
                "bad_threshold",
                f"使用了数值比较 {op},但字段 {field_spec.key!r} 类型为 {field_spec.type}",
                loc,
            )
        )
        return False
    ok, coerced, error = coerce(threshold, field_spec.type)
    if not ok or coerced != threshold:
        issues.append(
            Issue(
                "error",
                "bad_threshold",
                f"threshold={show(threshold)} 与字段 {field_spec.key!r} 类型 {field_spec.type} 不匹配:"
                f"{error or '类型不同'}",
                loc,
            )
        )
        return False
    return True


# ---------------------------------------------------------------------------
# shared helpers


def _warn_unknown(raw: dict[str, Any], allowed: set[str], loc: str, issues: list[Issue]) -> None:
    for key in raw:
        if key not in allowed:
            issues.append(
                Issue(
                    "warning",
                    "unknown_key",
                    f"未知键 {key!r};已知键: {', '.join(sorted(allowed))}",
                    loc,
                )
            )


def _require_str(
    raw: dict[str, Any],
    key: str,
    loc: str,
    issues: list[Issue],
    choices: set[str] | None = None,
) -> str | None:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        issues.append(Issue("error", "missing_field", f"缺少非空字符串 {key!r}", loc))
        return None
    if choices is not None and value not in choices:
        issues.append(
            Issue("error", "bad_value", f"{key}={value!r} 不合法;允许: {', '.join(sorted(choices))}", loc)
        )
        return None
    return value


def _require_int(
    raw: dict[str, Any],
    key: str,
    loc: str,
    issues: list[Issue],
    minimum: int | None = None,
) -> int | None:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        issues.append(Issue("error", "missing_field", f"缺少整数 {key!r}(轮询次数,从 1 计数)", loc))
        return None
    if minimum is not None and value < minimum:
        issues.append(Issue("error", "bad_value", f"{key} 必须 >= {minimum}", loc))
        return None
    return value


def _require_list(
    raw: dict[str, Any], key: str, loc: str, issues: list[Issue]
) -> list[Any] | None:
    value = raw.get(key)
    if not isinstance(value, list):
        issues.append(Issue("error", "missing_field", f"缺少数组 {key!r}", loc))
        return None
    return value


def _suggest(name: str, candidates: list[str]) -> list[str]:
    return difflib.get_close_matches(name, candidates, n=3, cutoff=0.6)
