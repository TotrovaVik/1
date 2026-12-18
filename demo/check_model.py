"""Проверка локального набора и оценка затрат первого года. Только стандартная библиотека."""

import argparse
import hashlib
import tomllib
from datetime import date
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def number(source, field):
    value = source[field]
    if type(value) not in (int, Decimal) or not Decimal(value).is_finite() or value < 0:
        raise ValueError(f"{field} — требуется неотрицательное число")
    return Decimal(value)


def costs(cost):
    if (
        not isinstance(cost["source"], str)
        or not cost["source"].strip()
        or type(cost["updated"]) is not date
    ):
        raise ValueError("Укажите источник и дату оценки")
    volume = number(cost, "contracts_per_month")
    baseline = number(cost, "baseline_per_month")
    if volume != volume.to_integral_value() or baseline != baseline.to_integral_value():
        raise ValueError("Число договоров должно быть целым")
    groups = cost["groups"]
    if set(groups) != {"manager", "engineers", "head"}:
        raise ValueError("Проверьте состав групп")
    minutes = value = Decimal(0)
    for group in groups.values():
        delta = number(group, "before") - number(group, "after")
        minutes += delta
        value += delta * number(group, "rate")
    engineer = number(groups["engineers"], "rate")
    manager = number(groups["manager"], "rate")
    once = (
        number(cost, "development_hours") + number(cost, "deployment_hours")
    ) * engineer + number(cost, "training_hours") * manager
    monthly = (
        number(cost, "support_hours") * engineer
        + number(cost, "hosting_monthly")
        + number(cost, "backups_monthly")
    )
    year = once + 12 * monthly
    # Считаем за 12 месяцев до округления стоимости времени одной карточки.
    annual_unit = value * 12 / 60
    saved = annual_unit * volume if volume else Decimal(0)
    hours = minutes * volume / 60 if volume else Decimal(0)
    print(f"Источник на {cost['updated']} — {cost['source']}")
    print(
        f"Разовые затраты {once:.2f} руб.\nЕжемесячные расходы {monthly:.2f} руб.\nРасходы первого года {year:.2f} руб."
    )
    print(
        f"Оценка времени на одну карточку {value / 60:.2f} руб.\n"
        f"Сравнение при нагрузке {baseline} в месяц — {annual_unit * baseline - year:+.2f} руб. за год"
    )
    if annual_unit > 0:
        last = int(year // annual_unit)
        # При сезонной нагрузке важна сумма за год. Равенство затрат и оценки даёт ноль.
        first_positive = int(year * 60 // value) + 1
        print(
            f"Минимальное число договоров за год для положительной разности — {first_positive}\n"
            f"Разность при нагрузке {last} в месяц — {annual_unit * last - year:+.2f} руб. за год\n"
            f"Минимальная месячная нагрузка для положительной разности — {last + 1}"
        )
    else:
        print("При таких трудозатратах рост нагрузки не даёт положительной разности.")
    print(f"Расчётное число договоров за месяц — {volume}")
    print(
        f"Разность на одну карточку {minutes} чел.-мин.\nРазность за месяц {hours:.2f} чел.-ч."
    )
    print(
        f"Оценка времени за год {saved:.2f} руб.\nЗа вычетом расходов первого года {saved - year:+.2f} руб."
    )


def check(path: Path):
    with path.open("rb") as stream:
        model = tomllib.load(stream, parse_float=Decimal)
    root = path.resolve().parent
    zone = ZoneInfo(model["demo"]["timezone"])
    if model["demo"]["stop_after"].tzinfo is None:
        raise ValueError("У срока показа нет часового пояса")
    users = model["users"]
    if any(set(u) != {"name", "login", "role"} for u in users.values()):
        raise ValueError("Для сотрудника укажите только имя, логин и роль")
    if len({u["login"].strip().lower() for u in users.values()}) != len(users):
        raise ValueError("Повтор логина")
    for alias, item in model["files"].items():
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"Укажите относительный путь к документу {alias}")
        target = (root / relative).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError(f"Не найден документ {alias}")
        data = target.read_bytes()
        if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
            raise ValueError(f"Проверьте PDF {alias}")
        print(alias, target.name, len(data), hashlib.sha256(data).hexdigest())
    for cycle in model["cycles"]:
        bundle = [model["files"][key] for key in cycle["files"]]
        if sum(item["kind"] == "contract" for item in bundle) != 1:
            raise ValueError("Нужен один договор в каждом комплекте")
        if not cycle["prepare_at"] < cycle["start"] or not cycle["tasks"]:
            raise ValueError("Проверьте подготовку и поручения")
        for who, task in cycle["tasks"].items():
            if users[who]["role"] != "developer" or not set(task["files"]) <= set(
                cycle["files"]
            ):
                raise ValueError(f"Проверьте поручение {who}")
        for answer in cycle.get("answers", []):
            if answer["by"] not in cycle["tasks"] or answer["at"] < cycle["start"]:
                raise ValueError("Ответ без выданного поручения")
    print("Контрольный кадр", model["demo"]["stop_after"].astimezone(zone))
    costs(model["cost"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "model", nargs="?", type=Path, default=Path(__file__).with_name("model.toml")
    )
    try:
        check(parser.parse_args().model)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        ArithmeticError,
        ZoneInfoNotFoundError,
    ) as error:
        raise SystemExit(f"Ошибка модели — {error}") from None
