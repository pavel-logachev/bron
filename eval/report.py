"""Таблицы только из агрегатов JSON: `python -m eval.report --help`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

DEFAULT_INPUTS = (
    ("Открытый", Path("eval/results/deepseek.json")),
    ("Открытый", Path("eval/results/glm.json")),
    ("Открытый", Path("eval/results/yandexgpt.json")),
)


def _number(value: float | None, precision: int = 2) -> str:
    return f"{value:.{precision}f}".replace(".", ",") if value is not None else "–"


def _time(value: float | None) -> str:
    return _number(value / 1000 if value is not None else None)


def _cell(value: str) -> str:
    return value.replace("|", r"\|").replace("\r", " ").replace("\n", " ").replace("<", "&lt;")


def _row(*values: Any) -> str:
    return "| " + " | ".join(_cell(str(value)) for value in values) + " |"


def _ratio(a: dict[str, Any]) -> str:
    return f"{a['passed']}/{a['total']} ({_number(a['pass_pct'])}%)" if a["total"] else "–"


def _latency(a: dict[str, Any], key: str) -> str:
    return f"{_time(a[key]['p50'])} / {_time(a[key]['p95'])}"


def _counts(values: dict[str, int]) -> str:
    return ", ".join(f"{name}: {count}" for name, count in values.items()) or "–"


def render_report(runs: list[tuple[str, dict[str, Any]]]) -> str:
    title = "# Прогон метрик «Брони»"
    lines = [
        title,
        "",
        "Сгенерировано командой `python -m eval.report` из JSON-агрегатов. Закрытые обращения и ответы не публикуются.",
        "",
        "Прохождение = проверки `expect` по итоговому ответу и инварианты БД. В знаменателе все кейсы, включая сбои и пропуски.",
        "Инструменты MCP исполняются без модели; разбор контекста общий для обоих каналов. p50/p95 – ближайший ранг. Задержка кейса включает подготовку и все ходы, но не ожидание семафора.",
        "Задержка хода измерена отдельно для успешных вызовов чата (включая кейсы, не прошедшие `expect`), без кейсов со сбоем модели.",
        "Токены и стоимость считаются по журналу агента, без разбора контекста. Резервная модель отключена. ЮKassa подменная: реальное списание, чеки и время до оплаты не измерялись.",
        "",
        "| Набор | Модель | Прошло | Не прошли | Пропуски | Сбои | Кейс p50/p95, с | Ход p50/p95, с | Токены вход / выход | ₽ |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, run in runs:
        a = run["summary"]
        lines.append(
            _row(
                label,
                run["model"],
                _ratio(a),
                a["failed"],
                a["skipped"],
                a["error"],
                _latency(a, "latency_ms"),
                _latency(a, "turn_ms"),
                f"{a['prompt_tokens']} / {a['completion_tokens']}",
                _number(a["cost_rub"], 4),
            )
        )
    lines.extend(
        [
            "",
            "## Инварианты",
            "",
            "Нарушения / число проверок; 0/0 означает, что проверять было нечего.",
            "",
            "| Набор | Модель | БД проверена, кейсы | Проверка | Нарушения / проверок |",
            "| --- | --- | ---: | --- | ---: |",
        ]
    )
    for label, run in runs:
        a = run["summary"]
        for name, counts in a["invariants"].items():
            lines.append(
                _row(
                    label,
                    run["model"],
                    a["invariant_cases_checked"],
                    name,
                    f"{counts['violations']}/{counts['checked']}",
                )
            )
    for label, run in runs:
        a = run["summary"]
        lines.extend(
            [
                "",
                f"## {_cell(label)} · {_cell(run['model'])}",
                "",
                f"Время стенда: `{run['now']}`.",
                "",
                f"Сбои: {_cell(_counts(a['errors']))}. Пропуски: {_cell(_counts(a['skip_reasons']))}.",
                "",
                "| Канал и роль | Прошло | Сбои | Пропуски | Причины пропусков | Кейс p50/p95, с | ₽ |",
                "| --- | ---: | ---: | ---: | --- | ---: | ---: |",
            ]
        )
        groups = [
            *a["by_channel"].items(),
            *((f"Роль: {role}", group) for role, group in a.get("by_role", {}).items()),
        ]
        groups.extend(
            (f"{channel} / {role}", group)
            for channel, roles in a.get("by_channel_role", {}).items()
            for role, group in roles.items()
            if group["total"]
        )
        for name, group in groups:
            lines.append(
                _row(
                    name,
                    _ratio(group),
                    group["error"],
                    group["skipped"],
                    _counts(group["skip_reasons"]),
                    _latency(group, "latency_ms"),
                    _number(group["cost_rub"], 4),
                )
            )
        if run.get("quiet"):
            continue
        lines.extend(
            [
                "",
                "| Тег | Прошло | Сбои | Пропуски | Кейс p50/p95, с | Токены вход / выход | ₽ |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for tag, group in a["by_tag"].items():
            lines.append(
                _row(
                    tag,
                    _ratio(group),
                    group["error"],
                    group["skipped"],
                    _latency(group, "latency_ms"),
                    f"{group['prompt_tokens']} / {group['completion_tokens']}",
                    _number(group["cost_rub"], 4),
                )
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result", nargs=2, action="append", metavar=("НАБОР", "JSON"))
    parser.add_argument("--out", type=Path, default=Path("eval/REPORT.md"))
    args = parser.parse_args(argv)
    inputs = [(name, Path(path)) for name, path in args.result] if args.result else DEFAULT_INPUTS
    try:
        runs = [(label, json.loads(path.read_text(encoding="utf-8"))) for label, path in inputs]
        args.out.write_text(render_report(runs), encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"Ошибка генерации отчета: {type(error).__name__}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
