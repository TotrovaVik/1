"""Аналитическая команда запускается отдельно. Исходный набор остаётся неизменным."""

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest


@pytest.fixture
def model(tmp_path):
    return shutil.copytree(Path("demo"), tmp_path / "model") / "model.toml"


def run_check(model, *changes, valid=True):
    text = model.read_text()
    for before, after in changes:
        assert text.count(before) == 1
        text = text.replace(before, after)
    model.write_text(text)
    result = subprocess.run(
        [sys.executable, Path("demo/check_model.py").resolve(), model],
        cwd=model.parent.parent,
        capture_output=True,
        text=True,
    )
    if valid:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0 and "Ошибка модели" in result.stderr
        assert "Traceback" not in result.stderr
        assert "За вычетом расходов" not in result.stdout
    return result.stdout


@pytest.mark.parametrize(
    ("volume", "hours", "value", "effect"),
    [
        (0, "0.00", "0.00", "-253800.00"),
        (24, "14.80", "194400.00", "-59400.00"),
        (31, "19.12", "251100.00", "-2700.00"),
        (32, "19.73", "259200.00", "+5400.00"),
    ],
)
def test_first_year_threshold(model, volume, hours, value, effect):
    report = run_check(
        model, ("contracts_per_month = 32", f"contracts_per_month = {volume}")
    )
    for fragment in (
        "Разовые затраты 201000.00 руб.",
        "Ежемесячные расходы 4400.00 руб.",
        "Расходы первого года 253800.00 руб.",
        "Оценка времени на одну карточку 675.00 руб.",
        "Минимальное число договоров за год для положительной разности — 377",
        "Разность при нагрузке 31 в месяц — -2700.00 руб. за год",
        "Минимальная месячная нагрузка для положительной разности — 32",
        "Разность на одну карточку 37 чел.-мин.",
        f"Разность за месяц {hours} чел.-ч.",
        f"Оценка времени за год {value} руб.",
        f"За вычетом расходов первого года {effect} руб.",
    ):
        assert fragment in report


def test_change_model_source_rate_and_volume(model):
    source = tomllib.loads(model.read_text())["cost"]["source"]
    report = run_check(
        model,
        (source, "Изменённая ставка разработчика"),
        ("updated = 2026-12-13", "updated = 2026-12-12"),
        ("rate = 1200", "rate = 1300"),
    )
    assert "Источник на 2026-12-12 — Изменённая ставка разработчика" in report
    assert "Разовые затраты 217500.00 руб." in report
    assert "Ежемесячные расходы 4600.00 руб." in report
    assert (
        "Минимальное число договоров за год для положительной разности — 395" in report
    )
    assert "Минимальная месячная нагрузка для положительной разности — 33" in report
    assert "За вычетом расходов первого года -7100.00 руб." in report
    report = run_check(model, ("contracts_per_month = 32", "contracts_per_month = 34"))
    assert "Оценка времени за год 282200.00 руб." in report
    assert "За вычетом расходов первого года +9500.00 руб." in report
    report = run_check(model, ("contracts_per_month = 34", "contracts_per_month = 0"))
    assert "Оценка времени за год 0.00 руб." in report
    assert "За вычетом расходов первого года -272700.00 руб." in report


def test_zero_balance_is_not_positive(model):
    report = run_check(model, ("backups_monthly = 500", "backups_monthly = 950"))
    assert "За вычетом расходов первого года +0.00 руб." in report
    assert (
        "Минимальное число договоров за год для положительной разности — 385" in report
    )
    assert "Минимальная месячная нагрузка для положительной разности — 33" in report


def test_no_time_saved(model):
    report = run_check(
        model,
        ("after = 36", "after = 60"),
        ("after = 80", "after = 90"),
        ("after = 12", "after = 15"),
    )
    assert "Оценка времени за год 0.00 руб." in report
    assert "За вычетом расходов первого года -253800.00 руб." in report
    assert "рост нагрузки не даёт положительной разности" in report
    assert "Минимальное число договоров за год" not in report


def test_increased_effort_is_negative(model):
    report = run_check(model, ("after = 36", "after = 96"))
    assert "Разность на одну карточку -23 чел.-мин." in report
    assert "Оценка времени за год -124800.00 руб." in report
    assert "За вычетом расходов первого года -378600.00 руб." in report
    assert "рост нагрузки не даёт положительной разности" in report
    empty = run_check(model, ("contracts_per_month = 32", "contracts_per_month = 0"))
    assert "Оценка времени за год 0.00 руб." in empty
    assert "Разность за месяц 0.00 чел.-ч." in empty


def test_model_excludes_secrets_and_absolute_paths(model):
    original = model.read_text()
    run_check(
        model,
        ('login = "orlova"', 'login = "orlova", password = "test-marker"'),
        valid=False,
    )
    model.write_text(original)
    run_check(model, ("r1/ТЗ.pdf", str(model.parent / "r1/ТЗ.pdf")), valid=False)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("after = 36", "after = -1"),
        ("before = 90", "before = nan"),
        ("rate = 1200", "rate = inf"),
        ("rate = 1500", 'rate = "1500"'),
        ("development_hours = 160", ""),
        ("training_hours = 3", "training_hours = true"),
        ("support_hours = 2", "support_hours = -0.5"),
        ("backups_monthly = 500", "backups_monthly = -1"),
        ("contracts_per_month = 32", "contracts_per_month = 1.5"),
        ("contracts_per_month = 32", "contracts_per_month = -1"),
        ("baseline_per_month = 24", "baseline_per_month = -2"),
        ("updated = 2026-12-13", 'updated = "2026-12-13"'),
        ("source = ", "source = ' ' # "),
        ("engineers = {", "other = {"),
    ],
)
def test_invalid_cost_input(model, before, after):
    run_check(model, (before, after), valid=False)
