"""Human-readable report rendering (Markdown)."""

from __future__ import annotations

from typing import Any

from .engine import Result, InstanceRun, FieldDiff, RuleDiff
from .values import show

VERDICT_LABELS = {
    "comparable": "可比",
    "comparable_via_mapping": "换名后可映射比较",
    "not_comparable": "不可比",
    "unknown": "无法判断",
}

SOURCE_LABELS = {
    "explicit": "显式",
    "default": "默认",
    "ignored_other_wire": "忽略(改名前键)",
}

CAUSE_LABELS = {
    "default_changed": "默认值变化(未显式配置)",
    "config_not_honored": "配置键未被本版读取",
    "ignored_after_rename": "换名后旧键被忽略",
    "value_differs": "两版读取到不同值",
    "presence_differs": "一侧有值、另一侧为空",
}


def render_markdown(result: Result) -> str:
    spec = result.spec
    lines: list[str] = []
    lines.append("# 转换前后输出验证报告")
    lines.append("")
    lines.append(
        f"- 旧版: `{spec.old_version}` → 新版: `{spec.new_version}`"
    )
    lines.append(
        f"- 轮询窗口: 1..{spec.polls};实例 {len(spec.instances)} 个,规则 {len(spec.rules)} 条,字段 {len(spec.fields)} 个"
    )
    lines.append("")

    _render_issues(lines, result)
    _render_verdicts(lines, result)
    _render_default_changes(lines, result)
    _render_mappings(lines, result)
    _render_instances(lines, result)
    return "\n".join(lines).rstrip() + "\n"


def _render_issues(lines: list[str], result: Result) -> None:
    if not result.issues:
        return
    lines.append("## 输入检查")
    lines.append("")
    for issue in result.issues:
        lines.append(f"- {issue.render()}")
    lines.append("")


def _render_verdicts(lines: list[str], result: Result) -> None:
    lines.append("## 告警可比性")
    lines.append("")
    if not result.rule_verdicts:
        lines.append("_没有规则。_")
        lines.append("")
        return
    lines.append("| 规则 | 字段 | 结论 | 窗口内翻转的实例 | 说明 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for verdict in result.rule_verdicts:
        flips = "、".join(verdict.flip_in_window) if verdict.flip_in_window else "—"
        note = verdict.note or "—"
        lines.append(
            f"| `{verdict.rule_id}` | `{verdict.field_key}` | **{VERDICT_LABELS[verdict.verdict]}** | {flips} | {note} |"
        )
    lines.append("")

    flip_details = [v for v in result.rule_verdicts if v.flip_in_window]
    new_only_details = [v for v in result.rule_verdicts if v.new_only_changed]
    if flip_details:
        lines.append("**窗口内翻转(旧→新,告警判定改变):**")
        lines.append("")
        for verdict in flip_details:
            rule = next(r for r in result.spec.rules if r.id == verdict.rule_id)
            for run in result.runs:
                if run.instance.id not in verdict.flip_in_window:
                    continue
                diff = next(d for d in run.rule_diffs if d.rule_id == rule.id)
                lines.append(
                    f"- ⚠ 实例 `{run.instance.id}` 上的 `{rule.id}`:旧版 {diff.old.render()} → "
                    f"新版 {diff.new.render()};原因:{CAUSE_LABELS.get(diff.cause or '', diff.cause or '—')}"
                )
        lines.append("")
    if new_only_details:
        lines.append(
            "**起点即新版的实例:新版判定与旧版模拟不同(反映回滚风险,不是上线可比性问题):**"
        )
        lines.append("")
        for verdict in new_only_details:
            rule = next(r for r in result.spec.rules if r.id == verdict.rule_id)
            for run in result.runs:
                if run.instance.id not in verdict.new_only_changed:
                    continue
                diff = next(d for d in run.rule_diffs if d.rule_id == rule.id)
                lines.append(
                    f"- 实例 `{run.instance.id}`:新版实际 {diff.new.render()};"
                    f"若按旧版读取配置则为 {diff.old.render()}(旧版键缺失或未被读取)"
                )
        lines.append("")


def _render_default_changes(lines: list[str], result: Result) -> None:
    lines.append("## 默认值变化且没有显式配置")
    lines.append("")
    if not result.default_changes:
        lines.append("_没有字段的默认值发生变化。_")
        lines.append("")
        return
    for report in result.default_changes:
        wire = (
            f"`{report.old_wire}` → `{report.new_wire}`"
            if report.old_wire != report.new_wire
            else f"`{report.old_wire}`(未改名)"
        )
        lines.append(
            f"### 字段 `{report.field_key}`({report.type},{wire})"
        )
        lines.append("")
        lines.append(
            f"- 旧版默认 `{show(report.old_default)}` → 新版默认 `{show(report.new_default)}`"
        )
        if report.all_configured:
            lines.append("- 所有实例都显式配置了新版键,默认值变化不会影响它们。")
        else:
            lines.append(
                f"- **切换后会落到新版默认值的实例**:{'、'.join(f'`{i}`' for i in report.unconfigured_instances)}"
            )
            lines.append(
                "  这些实例没有写新版键,切换后直接采用新版默认值,告警行为可能随之漂移。"
            )
        if report.only_old_key:
            lines.append(
                f"- **只写了旧键 `{report.old_wire}`、未写新键 `{report.new_wire}` 的实例**:"
                f"{'、'.join(f'`{i}`' for i in report.only_old_key)};切换后旧键被忽略,同样会落到新版默认值。"
            )
        if report.never_configured:
            lines.append(
                f"- **从未配置该字段的实例**:{'、'.join(f'`{i}`' for i in report.never_configured)}"
            )
        if report.only_new_key:
            lines.append(
                f"- **只写了新键 `{report.new_wire}`、未写旧键 `{report.old_wire}` 的实例**:"
                f"{'、'.join(f'`{i}`' for i in report.only_new_key)};若回滚到旧版,配置会被忽略并落到旧版默认值。"
            )
        lines.append("")


def _render_mappings(lines: list[str], result: Result) -> None:
    renamed = [item for item in result.mappings if item.old_wire != item.new_wire]
    lines.append("## 字段映射(仅换名 vs 也改默认值)")
    lines.append("")
    lines.append("| 规范名 | 类型 | 旧 wire | 新 wire | 默认值 | 配置应写 | 说明 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for item in result.mappings:
        default_text = (
            f"`{show(item.old_default)}` → `{show(item.new_default)}`(变)"
            if item.default_changed
            else f"`{show(item.old_default)}`(不变)"
        )
        lines.append(
            f"| `{item.field_key}` | {item.type} | `{item.old_wire}` | `{item.new_wire}` | "
            f"{default_text} | `{item.config_key_to_use}` | {item.note or '—'} |"
        )
    lines.append("")
    if renamed:
        lines.append("**换名字段**:比较新旧告警前,请按下表把两侧输出对齐到规范名:")
        lines.append("")
        lines.append("| 规范名 | 旧版读取 | 新版读取 |")
        lines.append("| --- | --- | --- |")
        for item in renamed:
            lines.append(f"| `{item.field_key}` | `{item.old_wire}` | `{item.new_wire}` |")
        lines.append("")
    otherwise = [item for item in result.mappings if item.default_changed and item.old_wire == item.new_wire]
    if otherwise:
        lines.append("**未改名但默认值变化**:")
        lines.append("")
        for item in otherwise:
            lines.append(
                f"- `{item.field_key}`:默认 `{show(item.old_default)}` → `{show(item.new_default)}`"
            )
        lines.append("")


def _render_instances(lines: list[str], result: Result) -> None:
    lines.append("## 实例回放")
    lines.append("")
    for run in result.runs:
        _render_instance(lines, run)


def _render_instance(lines: list[str], run: InstanceRun) -> None:
    instance = run.instance
    lines.append(f"### 实例 `{instance.id}`")
    lines.append("")
    if run.switches_within_window:
        first = run.first_new_poll
        lines.append(
            f"- 起始版本: `{instance.start}`;第 **{first}** 轮起切换为 `new_version`"
            f"(切换前最后一次旧版轮询为第 {run.last_old_poll} 轮)"
        )
    else:
        lines.append(
            f"- 起始版本: `{instance.start}`;switch_poll={instance.switch_poll} 超出窗口,"
            "本次回放中始终为旧版"
        )
    config_text = (
        ", ".join(f"`{key}={show(value)}`" for key, value in sorted(instance.config.items()))
        if instance.config
        else "无"
    )
    lines.append(f"- 显式配置: {config_text}")
    lines.append("")

    _render_timeline(lines, run)
    _render_wire_table(lines, run)
    _render_field_diffs(lines, run)
    _render_rule_diffs(lines, run)


def _render_timeline(lines: list[str], run: InstanceRun) -> None:
    lines.append("#### 逐轮输出")
    lines.append("")
    header = "| 轮询 | 版本 | payload |"
    sep = "| --- | --- | --- |"
    lines.append(header)
    lines.append(sep)
    for item in run.timeline:
        payload = ", ".join(f"`{key}={show(value)}`" for key, value in item.payload.items())
        alert_text = ";".join(
            f"{rule}:{outcome.status}" for rule, outcome in item.alerts.items()
        )
        lines.append(f"| {item.poll} | {item.version} | {payload}<br>告警:{alert_text} |")
    lines.append("")


def _render_wire_table(lines: list[str], run: InstanceRun) -> None:
    if not run.wire_changes:
        return
    lines.append("#### 换名映射")
    lines.append("")
    lines.append("| 规范名 | 旧键 | 旧值 | 新键 | 新值 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for change in run.wire_changes:
        lines.append(
            f"| `{change.field_key}` | `{change.wire_old}` | {show(change.old_value)} | "
            f"`{change.wire_new}` | {show(change.new_value)} |"
        )
    lines.append("")


def _render_field_diffs(lines: list[str], run: InstanceRun) -> None:
    changed = [item for item in run.field_diffs if item.changed]
    lines.append("#### 字段差异(切换前后)")
    lines.append("")
    if not changed:
        lines.append("_所有字段切换前后取值一致。_")
        lines.append("")
    else:
        lines.append("| 字段 | 旧版 | 新版 | 来源 | 原因 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for item in changed:
            lines.append(
                f"| `{item.field_key}` | {show(item.old_reading.value)} | {show(item.new_reading.value)} | "
                f"{SOURCE_LABELS.get(item.old_reading.source, item.old_reading.source)} / "
                f"{SOURCE_LABELS.get(item.new_reading.source, item.new_reading.source)} | "
                f"{CAUSE_LABELS.get(item.cause or '', item.cause or '—')} |"
            )
        lines.append("")


def _render_rule_diffs(lines: list[str], run: InstanceRun) -> None:
    lines.append("#### 告警判定(同一配置在旧版与新版下)")
    lines.append("")
    lines.append("| 规则 | 旧版 | 新版 | 判定 | 说明 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for item in run.rule_diffs:
        if item.same_decision:
            verdict = "一致" if not item.value_changed else "判定一致,但值已变"
        else:
            verdict = "**判定改变**"
        note = "—"
        if item.cause:
            note = CAUSE_LABELS.get(item.cause, item.cause)
        elif item.value_changed:
            note = "值接近阈值,切换后可能翻转"
        lines.append(
            f"| `{item.rule_id}` | {item.old.render()} | {item.new.render()} | {verdict} | {note} |"
        )
    lines.append("")


def render_text_summary(result: Result) -> str:
    """Short plain-text summary suitable for a terminal."""
    spec = result.spec
    lines = [
        f"转换验证 {spec.old_version} -> {spec.new_version} | 轮询 {spec.polls} 轮 | "
        f"实例 {len(spec.instances)} | 规则 {len(spec.rules)}"
    ]
    errors = [issue for issue in result.issues if issue.level == "error"]
    warnings = [issue for issue in result.issues if issue.level == "warning"]
    if errors:
        lines.append(f"输入错误 {len(errors)} 条,结果不可用")
    if warnings:
        lines.append(f"输入警告 {len(warnings)} 条")
    for verdict in result.rule_verdicts:
        label = VERDICT_LABELS[verdict.verdict]
        extra = f" (窗口内翻转实例 {len(verdict.flip_in_window)})" if verdict.flip_in_window else ""
        if verdict.new_only_changed:
            extra += f" (新版实例判定不同 {len(verdict.new_only_changed)})"
        lines.append(f"  规则 {verdict.rule_id}: {label}{extra}")
    for report in result.default_changes:
        if report.all_configured:
            lines.append(f"  默认值变化 {report.field_key}: 全部实例已写新版键")
        else:
            lines.append(
                f"  默认值变化 {report.field_key}: {len(report.unconfigured_instances)} 个实例未写新版键 "
                f"({', '.join(report.unconfigured_instances)})"
            )
    return "\n".join(lines)
