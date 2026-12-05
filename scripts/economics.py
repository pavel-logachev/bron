"""Пересчитать сводку и таблицы в docs/ECONOMICS.md: uv run python scripts/economics.py --write."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from math import ceil
from pathlib import Path
from statistics import median

from bron.llm.gateway import PRICE_PER_1M

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs/ECONOMICS.md"
SAMPLE = ROOT / "docs/economics/turns.csv"
MODELS = {"deepseek-v4.1-flash/latest": "DeepSeek V4.1 Flash", "glm-5.4/latest": "GLM 5.4"}
D = Decimal


@dataclass(frozen=True)
class Assumptions:
    price: int = 3000
    prepay_pct: int = 30
    weekly: int = 20
    weeks: int = 4
    paid_pct: int = 75
    no_show_pct: tuple[int, ...] = (5, 10, 20)
    subscription: int = 1490
    visit_variable_cost: int = 600
    card_pct: Decimal = Decimal("3.5")
    vat_pct: int = 22
    vps_month: int = 1920
    vps_share_pct: int = 10


@dataclass(frozen=True)
class Result:
    a: Assumptions
    bookings: int
    paid: Decimal
    deposit: Decimal
    fee: Decimal
    vps_per_paid: Decimal
    direct_break_even: int
    break_even: int


def calculate(a: Assumptions = Assumptions()) -> Result:
    bookings = a.weekly * a.weeks
    paid = D(bookings * a.paid_pct) / 100
    deposit = D(a.price * a.prepay_pct) / 100
    fee = (deposit * a.card_pct / 100 * (1 + D(a.vat_pct) / 100)).quantize(D("0.01"), ROUND_HALF_UP)
    vps = D(a.vps_month * a.vps_share_pct) / 100 / paid
    contribution = a.price - a.visit_variable_cost
    direct = ceil(D(a.subscription) / contribution)
    # Комиссия есть и на исходные, и на новые состоявшиеся визиты.
    full = ceil((a.subscription + paid * fee) / (contribution - fee))
    return Result(a, bookings, paid, deposit, fee, vps, direct, full)


def number(n: Decimal | int, places: int = 0) -> str:
    rounded = D(n).quantize(D(1).scaleb(-places), ROUND_HALF_UP)
    return f"{rounded:,.{places}f}".replace(",", " ").replace(".", ",")


def runs_by_model() -> dict[str, dict[int, Decimal]]:
    runs: dict[str, dict[int, Decimal]] = {model: {} for model in MODELS}
    with SAMPLE.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            model, run = row["model"], int(row["run"])
            inp, out = map(D, PRICE_PER_1M[model])
            cost = (int(row["prompt_tokens"]) * inp + int(row["completion_tokens"]) * out) / 1_000_000
            runs[model][run] = runs[model].get(run, D(0)) + cost
    return runs


def sections(a: Assumptions = Assumptions()) -> dict[str, str]:
    r = calculate(a)
    per_model = runs_by_model()
    short_measure = []
    measured = [
        "| Модель | Диалогов | Медиана, ₽ | Минимум, ₽ | Максимум, ₽ |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    cost = [
        "| Модель | LLM на оплаченную запись, ₽ | VPS, ₽ | Затраты «Брони», ₽ | Комиссия студии, ₽ | Вместе, ₽ |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for model, name in MODELS.items():
        values = list(per_model[model].values())
        middle, lo, hi = median(values), min(values), max(values)
        short_measure.append(f"{name} {number(middle, 2)} ₽ ({number(lo, 2)}–{number(hi, 2)})")
        measured.append(
            f"| {name} | {len(values)} | {number(middle, 2)} | {number(lo, 2)} | {number(hi, 2)} |"
        )
        llm = middle * r.bookings / r.paid
        bron = llm + r.vps_per_paid
        cost.append(
            f"| {name} | {number(llm, 2)} | {number(r.vps_per_paid, 2)} | {number(bron, 2)} "
            f"| {number(r.fee, 2)} | {number(bron + r.fee, 2)} |"
        )
    losses = [
        "| Неявки | Пустых окон в неделю | Потенциальная выручка за неделю | За расчетный месяц |",
        "| ---: | ---: | ---: | ---: |",
    ]
    monthly = []
    for pct in a.no_show_pct:
        empty = D(a.weekly * pct) / 100
        weekly_loss = empty * a.price
        monthly.append(number(weekly_loss * a.weeks))
        losses.append(
            f"| {pct}% | {number(empty, 1).removesuffix(',0')} | {number(weekly_loss)} ₽ | {monthly[-1]} ₽ |"
        )
    summary = [
        f"- **Расчет.** {a.weekly} записей в неделю по {number(a.price)} ₽: неявки "
        f"{' / '.join(f'{p}%' for p in a.no_show_pct)} оставляют незанятыми окна на "
        f"{' / '.join(monthly)} ₽ за расчетный месяц.[16][17]",
        f"- **Замер.** Модель на диалог: {'; '.join(short_measure)}.[4][18]",
        f"- **Расчет.** Предоплата {number(r.deposit)} ₽, базовая комиссия по карте "
        f"{number(r.fee, 2)} ₽; доля VPS {number(r.vps_per_paid, 2)} ₽ на оплаченную запись.[1][5][17]",
        f"- **Гипотеза тарифа.** {number(a.subscription)} ₽ в месяц. При переходе с бесплатных переводов "
        f"порог в расчетном сценарии – {r.break_even} дополнительных состоявшихся визита.[17]",
        f"- **Расчет для ЮKassa.** {number(r.paid)} депозитов по {number(r.deposit)} ₽ дают "
        f"{number(r.paid * r.deposit)} ₽ оборота на мастера за расчетный месяц до возвратов.[17]",
    ]
    setup = (
        f"**Допущения.** {a.weekly} записей в неделю, {a.weeks} недели в расчетном месяце, "
        f"все по цене классики. Неявившийся клиент не платит, окно повторно не продается.[16][17]"
    )
    flows = (
        f"**Расчет.** {number(r.bookings)} попыток записи в расчетном месяце, {a.paid_pct}% оплачены "
        f"({number(r.paid)} записей). На каждую попытку закладываем полную медиану диалога. "
        f"Доля студии на общем VPS – допущение {a.vps_share_pct}% от {number(a.vps_month)} ₽ в месяц, "
        f"то есть {number(D(a.vps_month * a.vps_share_pct) / 100)} ₽. "
        f"Распределяем модель и VPS на оплаченные записи. Депозит – {a.prepay_pct}% от "
        f"{number(a.price)} ₽, комиссия карты {number(r.fee, 2)} ₽.[1][5][16][17][18]"
    )
    break_even = (
        f"**Расчет.** При переменных затратах {number(a.visit_variable_cost)} ₽ на визит "
        f"его вклад до эквайринга составляет {number(a.price - a.visit_variable_cost)} ₽. "
        f"Подписку в {number(a.subscription)} ₽ покрывает {r.direct_break_even} вернувшееся окно, "
        f"если эквайринг уже был подключен на тех же условиях. При переходе с условно бесплатных переводов "
        f"закладываем {number(r.paid)} комиссий на прежних записях ({number(r.paid * r.fee, 2)} ₽) "
        f"и по {number(r.fee, 2)} ₽ на новом визите. Порог: округляем вверх "
        f"({number(a.subscription)} + {number(r.paid * r.fee, 2)}) / "
        f"{number(a.price - a.visit_variable_cost - r.fee, 2)} = {r.break_even} визита. "
        f"Сэкономленное время и возвраты здесь не учитываем.[17]"
    )
    return {
        "summary": "\n".join(summary),
        "setup": setup,
        "losses": "\n".join(losses),
        "measured": "\n".join(measured),
        "flows": flows,
        "cost": "\n".join(cost),
        "break-even": break_even,
        "volume": (
            f"**Расчет.** {number(r.bookings)} попыток × {a.paid_pct}% оплат × {number(r.deposit)} ₽ "
            f"= {number(r.paid * r.deposit)} ₽ предоплат на мастера за расчетный месяц до возвратов. "
            f"При базовой ставке карт это {number(r.paid * r.fee, 2)} ₽ комиссий с НДС. "
            "Доплата за визит остается за рамками этого оборота. Предоплата засчитывается в цену услуги.[1][16][17]"
        ),
    }


def render(text: str) -> str:
    for name, body in sections().items():
        begin, end = f"<!-- economics:{name} -->", f"<!-- /economics:{name} -->"
        before, _, remainder = text.partition(begin)
        if not remainder or remainder.count(end) != 1 or begin in remainder:
            raise ValueError(f"Нет однозначных границ блока {name}")
        _, _, after = remainder.partition(end)
        text = f"{before}{begin}\n{body}\n{end}{after}"
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Обновить расчетные блоки в документе")
    args = parser.parse_args()
    current = DOC.read_text(encoding="utf-8")
    updated = render(current)
    if args.write:
        DOC.write_text(updated, encoding="utf-8", newline="\n")
    elif updated != current:
        parser.exit(1, "Расчеты отличаются от документа. Запустите с --write.\n")


if __name__ == "__main__":
    main()
