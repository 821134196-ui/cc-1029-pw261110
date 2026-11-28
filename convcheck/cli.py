"""Command-line entry point.

Exit codes:
  0  spec and replay succeeded, golden output (if given) matched exactly
  1  golden output mismatched (differences printed)
  2  spec could not be parsed / failed validation
"""

from __future__ import annotations

import argparse
import sys

from .engine import compute
from .expected import compare_expected, load_expected
from .report import render_markdown, render_text_summary
from .spec import SpecError, load_spec


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convcheck",
        description="离线验证采集进程新旧版本的字段映射与告警可比性,并回放转换前后输出。",
    )
    parser.add_argument("spec", help="spec JSON 文件路径(用 - 从 stdin 读取)")
    parser.add_argument(
        "--expected",
        metavar="FILE",
        help="golden 输出 JSON(按实例与轮询记录期望值);给出时做逐项比对",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json", "text"),
        default="markdown",
        help="输出格式(默认 markdown;json 用于机器比对或归档)",
    )
    parser.add_argument(
        "-o",
        "--output",
        metavar="FILE",
        help="写入文件而不是标准输出",
    )
    return parser


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        spec_text = _read(args.spec)
    except OSError as exc:
        print(f"错误: 无法读取 spec:{exc}", file=sys.stderr)
        return 2

    try:
        spec, issues = load_spec(spec_text)
    except SpecError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    if spec is None:
        print("输入校验未通过:", file=sys.stderr)
        for issue in issues:
            print(f"  {issue.render()}", file=sys.stderr)
        return 2

    result = compute(spec, issues)

    failures: list[str] = []
    if args.expected:
        try:
            expected_text = _read(args.expected)
            expected = load_expected(expected_text)
        except (OSError, SpecError) as exc:
            print(f"错误: 无法读取期望输出:{exc}", file=sys.stderr)
            return 2
        mismatches = compare_expected(result, expected)
        if mismatches:
            failures = [item.render() for item in mismatches]

    if args.format == "json":
        if failures:
            # Failures go to stderr so stdout stays a clean document for diffing.
            rendered = result.to_json()
            output = rendered
            for line in failures:
                print(f"比对失败: {line}", file=sys.stderr)
        else:
            output = result.to_json()
    elif args.format == "text":
        output = render_text_summary(result)
        if failures:
            output += "\n比对失败:\n" + "\n".join(f"  {line}" for line in failures)
    else:
        output = render_markdown(result)
        if failures:
            output += "\n## golden 比对失败\n\n"
            for line in failures:
                output += f"- {line}\n"

    if args.output:
        try:
            with open(args.output, "w", encoding="utf-8") as handle:
                handle.write(output)
                if not output.endswith("\n"):
                    handle.write("\n")
        except OSError as exc:
            print(f"错误: 无法写入 {args.output}:{exc}", file=sys.stderr)
            return 2
    else:
        sys.stdout.write(output)
        if not output.endswith("\n"):
            sys.stdout.write("\n")

    return 1 if failures else 0
