"""Tests for the snapshot maths.

Almost everything here is a pure function over a list of readings — no
database, no network. Importing ``publish`` is safe without configuration
because the engine is built lazily on first use.

The exception is ``TestStandaloneEntryPoint``, which starts ``publish.py`` as a
process, because the wiring it guards is not reachable any other way. It still
reaches no database: the address it passes points at a port nothing listens on.
"""

import json
import os
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from conftest import BASE
from daytime import _percentile, _weighted_percentile
from publish import (
    ARTIFACT_DELTA_MGDL,
    COMPARE_MIN_AVG_MGDL,
    COMPARE_MIN_TIR_PP,
    DAY_MIN_COVERAGE,
    FORECAST_MAX_AGE,
    TARGET_HIGH_MGDL,
    TARGET_LOW_MGDL,
    TIGHT_HIGH_MGDL,
    _artifacts,
    _patched,
    _compare,
    _daily,
    _db_last_success,
    _downsample,
    _events,
    _forecast,
    _gaps,
    _gmi,
    _stats,
    _stored_last_success,
    _now,
    _trend,
    build_heavy,
    build_live,
    build_snapshot,
    merge_snapshot,
    publish,
)


def readings(*values, step_minutes=5, start=BASE):
    """Build readings spaced evenly apart."""

    return [(start + timedelta(minutes=step_minutes * i), v) for i, v in enumerate(values)]


def unix(moment):
    return int(moment.replace(tzinfo=timezone.utc).timestamp())


class TestDownsample:
    def test_empty_input_gives_no_points(self):
        assert _downsample([], 5, TARGET_LOW_MGDL) == []

    def test_averages_within_a_bucket(self):
        # Три замера в пределах одного 15-минутного окна складываются в один.
        data = readings(100, 110, 120, step_minutes=1)
        points = _downsample(data, 15, TARGET_LOW_MGDL)

        assert len(points) == 1
        assert points[0][1] == 110

    def test_separate_buckets_stay_separate(self):
        data = readings(100, 200, step_minutes=60)
        points = _downsample(data, 15, TARGET_LOW_MGDL)

        assert [p[1] for p in points] == [100, 200]

    def test_points_are_sorted_by_time(self):
        data = readings(100, 110, 120, step_minutes=30)
        points = _downsample(data, 15, TARGET_LOW_MGDL)

        assert [p[0] for p in points] == sorted(p[0] for p in points)

    def test_bucket_timestamps_align_to_the_step(self):
        step = 15
        points = _downsample(readings(100, 110, step_minutes=7), step, TARGET_LOW_MGDL)

        assert all(p[0] % (step * 60) == 0 for p in points)

    def test_a_bucket_that_dipped_below_keeps_its_dip(self):
        # Тот самый случай: провал до 65 и два спокойных соседа. Среднее даёт
        # 98 — «ниже нормы не было», — а корзина обязана отдать 65.
        data = readings(120, 65, 110, step_minutes=1)
        points = _downsample(data, 15, TARGET_LOW_MGDL)

        assert points[0][1] == 65

    def test_a_bucket_above_the_threshold_still_averages(self):
        # Только вниз и только за порогом: пики усредняются, как усреднялись.
        data = readings(100, 300, 110, step_minutes=1)
        points = _downsample(data, 15, TARGET_LOW_MGDL)

        assert points[0][1] == 170


class TestStats:
    def test_no_readings_gives_nothing(self):
        assert _stats([]) is None

    def test_counts_time_in_range(self):
        # Ровно половина внутри 70–180, четверть ниже, четверть выше.
        data = readings(100, 150, 50, 250)
        stats = _stats(data)

        assert stats["tir"] == 50.0
        assert stats["below"] == 25.0
        assert stats["above"] == 25.0
        assert stats["tir"] + stats["below"] + stats["above"] == 100.0

    def test_range_boundaries_count_as_in_range(self):
        stats = _stats(readings(TARGET_LOW_MGDL, TARGET_HIGH_MGDL))

        assert stats["tir"] == 100.0

    def test_tight_range_is_a_part_of_the_target_range(self):
        # 100 — в узком, 160 — только в целевом, 50 и 250 — ни в одном.
        stats = _stats(readings(100, 160, 50, 250))

        assert stats["titr"] == 25.0
        assert stats["tir"] == 50.0
        assert stats["above_tight"] == 50.0
        assert stats["titr"] + stats["below"] + stats["above_tight"] == 100.0

    def test_tight_range_boundaries_count_as_in_range(self):
        assert _stats(readings(TARGET_LOW_MGDL, TIGHT_HIGH_MGDL))["titr"] == 100.0
        assert _stats(readings(TIGHT_HIGH_MGDL + 1))["titr"] == 0.0

    def test_reports_average_and_extremes(self):
        stats = _stats(readings(80, 100, 120))

        assert stats["avg"] == 100.0
        assert stats["min"] == 80
        assert stats["max"] == 120
        assert stats["count"] == 3

    def test_constant_readings_have_no_variation(self):
        assert _stats(readings(120, 120, 120))["cv"] == 0.0

    def test_variation_grows_with_spread(self):
        steady = _stats(readings(110, 120, 130))["cv"]
        jumpy = _stats(readings(60, 120, 180))["cv"]

        assert jumpy > steady


class TestTimeWeighting:
    """Сводки считаются по времени, а не по числу замеров.

    Шаг записи неоднороден: живой опрос минутный, бэкфилл — пятиминутный.
    Плотный час не должен перевешивать редкий, а при равномерном шаге все
    числа обязаны совпасть с прежними до последнего знака.
    """

    def test_equal_weights_match_the_plain_percentile(self):
        values = [140, 90, 200, 110, 75, 160, 130]
        pairs = [(v, 300.0) for v in values]

        for q in (10, 25, 50, 75, 90):
            assert _weighted_percentile(pairs, q) == pytest.approx(
                _percentile(values, q)
            )

    def test_heavier_values_pull_the_percentile(self):
        pairs = [(100, 300.0), (150, 900.0), (200, 600.0)]

        assert _weighted_percentile(pairs, 50) == pytest.approx(166.67, abs=0.01)

    def test_a_dense_hour_does_not_outweigh_a_sparse_one(self):
        # Час минутных 200 и час пятиминутных 100 покрывают одинаковое время:
        # по замерам их 60 против 12, по времени — поровну.
        dense = readings(*[200] * 60, step_minutes=1)
        sparse = readings(*[100] * 12, step_minutes=5, start=BASE + timedelta(hours=1))
        stats = _stats(dense + sparse)

        assert stats["avg"] == 150.0
        assert stats["tir"] == 50.0
        assert stats["above"] == 50.0

    def test_a_reading_before_silence_is_capped(self):
        # Точка перед двухчасовым молчанием представляет 15 минут, а не два
        # часа: молчание не покрыто никем.
        lone = readings(250)
        dense = readings(*[100] * 61, step_minutes=1, start=BASE + timedelta(hours=2))
        stats = _stats(lone + dense)

        assert stats["avg"] == pytest.approx(129.6, abs=0.1)


class TestGaps:
    """Молчание сенсора: что попадает в полосу «нет сигнала» на графике."""

    def window(self, hours=48):
        return BASE - timedelta(hours=hours)

    def test_steady_readings_have_no_gaps(self):
        assert _gaps(readings(*[120] * 12), self.window()) == []

    def test_a_single_missed_reading_is_not_silence(self):
        # Десять минут между замерами — обычная задержка выгрузки.
        data = readings(120, 120, step_minutes=10)

        assert _gaps(data, self.window()) == []

    def test_a_sensor_change_becomes_one_gap(self):
        data = [(BASE, 120.0), (BASE + timedelta(minutes=100), 130.0)]

        assert _gaps(data, self.window()) == [
            {
                "start": unix(BASE),
                "end": unix(BASE + timedelta(minutes=100)),
                "minutes": 100,
            }
        ]

    def test_the_gap_keeps_raw_edges_not_bucket_edges(self):
        # Замеры встали не на границу пятиминутной корзины, и длительность
        # обязана остаться той, что между ними, а не округлённой к шагу.
        left = BASE + timedelta(minutes=3)
        data = [(left, 120.0), (left + timedelta(minutes=97), 130.0)]

        assert _gaps(data, self.window())[0]["minutes"] == 97

    def test_a_gap_that_ended_before_the_window_is_dropped(self):
        old = BASE - timedelta(days=5)
        data = [(old, 120.0), (old + timedelta(hours=2), 130.0), (BASE, 120.0)]

        # Молчание пятидневной давности за окном; разрыв до BASE — внутри.
        assert [gap["minutes"] for gap in _gaps(data, self.window())] == [
            round(timedelta(days=5, hours=-2).total_seconds() / 60)
        ]

    def test_silence_that_still_lasts_is_left_to_the_page(self):
        # Правого края у него нет: последний замер — не конец молчания.
        data = readings(120, 130)

        assert _gaps(data, self.window()) == []


class TestArtifacts:
    """Пометка «возможный шум сенсора»: что попадает в кольца на графике."""

    def window(self, hours=48):
        return BASE - timedelta(hours=hours)

    @staticmethod
    def series(*values, step=60):
        return [(BASE + timedelta(seconds=step * i), float(v)) for i, v in enumerate(values)]

    def test_steady_readings_are_not_flagged(self):
        data = readings(120, 121, 120, 122, 121, step_minutes=1)

        assert _artifacts(data, self.window()) == []

    def test_a_spike_and_return_is_flagged_on_the_spike(self):
        # 3,5 → 3,9 → 3,3: точка выскочила и вернулась — как 08.10 в 10:24.
        data = self.series(90, 100, 82)

        assert _artifacts(data, self.window()) == [
            {
                "t": unix(BASE + timedelta(seconds=60)),
                "mgdl": 100,
                "dv": 0.56,
                "back": -1.0,
                "dsec": 120,
            }
        ]

    def test_a_fast_steady_rise_is_not_noise(self):
        # 4,9 → 5,6 → 6,9 → 7,2: быстро, но в одну сторону — подъём после еды.
        data = self.series(89, 100, 124, 130)

        assert _artifacts(data, self.window()) == []

    def test_a_small_wiggle_is_not_flagged(self):
        # Туда-обратно на 5 мг/дл — меньше порога в 7,2.
        data = self.series(100, 105, 100)

        assert _artifacts(data, self.window()) == []

    def test_one_small_side_is_not_enough(self):
        # Вверх на 15, вниз только на 4: игла должна вернуться, а не осесть.
        data = self.series(100, 115, 111)

        assert _artifacts(data, self.window()) == []

    def test_a_slow_return_is_not_a_spike(self):
        # Обратный скачок дольше двух минут — уже не игла, а движение кривой.
        data = [
            (BASE, 100.0),
            (BASE + timedelta(seconds=60), 115.0),
            (BASE + timedelta(seconds=240), 100.0),
        ]

        assert _artifacts(data, self.window()) == []

    def test_a_compression_low_is_one_mark_on_the_dip(self):
        # Провал и мгновенный отскок — одна пометка на дне, а не две по бокам.
        data = self.series(100, 80, 105)

        assert [(a["mgdl"], a["dv"], a["back"]) for a in _artifacts(data, self.window())] == [
            (80, -1.11, 1.39)
        ]

    def test_the_last_reading_waits_for_its_neighbour(self):
        # Обратного скачка ещё нет — пометки тоже.
        data = self.series(100, 100, 120)

        assert _artifacts(data, self.window()) == []

    def test_a_spike_before_the_window_is_dropped(self):
        old = BASE - timedelta(days=5)
        data = [
            (old, 100.0),
            (old + timedelta(seconds=60), 120.0),
            (old + timedelta(seconds=120), 100.0),
            *self.series(100, 120, 100),
        ]

        assert [a["t"] for a in _artifacts(data, self.window())] == [
            unix(BASE + timedelta(seconds=60))
        ]

    def test_delta_threshold_matches_the_published_constant(self):
        # Порог — 0,4 ммоль/л в мг/дл: тест ловит расхождение, если константу
        # подправят и забудут про эквивалент.
        assert ARTIFACT_DELTA_MGDL == pytest.approx(0.4 * 18, abs=0.01)


class TestDaily:
    """Подневная сводка месяца: сутки нарезаются по местной полуночи.

    ``BASE`` из conftest — ровно местная полночь Белграда, поэтому окна,
    кратные суткам от него, ложатся на календарные дни без обрезков.
    """

    def full_day(self, start, hours=24):
        """Замер каждые 5 минут — номинальная плотность сенсора."""

        return [
            (start + timedelta(minutes=5 * i), 120.0) for i in range(int(hours * 12))
        ]

    def test_the_array_is_dense_an_empty_day_stays_in_it(self):
        # Три дня, средний — без единого показания: сенсор был снят.
        data = self.full_day(BASE) + self.full_day(BASE + timedelta(days=2))

        days = _daily(data, BASE + timedelta(days=3), timedelta(days=3))

        assert len(days) == 3
        assert days[0]["partial"] is False
        # Пустой день — только границы и нулевой счёт, без выдуманных сводок.
        assert days[1] == {
            "start": unix(BASE + timedelta(days=1)),
            "end": unix(BASE + timedelta(days=2)),
            "count": 0,
        }

    def test_window_edges_clip_the_first_and_last_day(self):
        now = BASE + timedelta(hours=12)
        span = timedelta(days=2)
        data = [(now - span + timedelta(minutes=5 * i), 120.0) for i in range(2 * 288)]

        days = _daily(data, now, span)

        assert len(days) == 3
        # start/end — наблюдаемый кусок суток, а не календарные границы.
        assert days[0]["start"] == unix(now - span)
        assert days[0]["partial"] is True
        assert days[1]["partial"] is False
        assert days[-1]["end"] == unix(now)
        assert days[-1]["partial"] is True

    def test_thin_coverage_marks_a_full_day_partial(self):
        # Календарные сутки целиком в окне, но замеров — треть ожидания.
        data = [(BASE + timedelta(minutes=5 * i), 120.0) for i in range(100)]

        day = _daily(data, BASE + timedelta(days=1), timedelta(days=1))[0]

        assert day["coverage"] < 100 * DAY_MIN_COVERAGE
        assert day["partial"] is True
        # Причина названа отдельно от факта: сутки не обрезаны, молчал сенсор.
        assert day["clipped"] is False

    def test_a_clipped_day_says_so_even_at_full_coverage(self):
        # Сегодняшние сутки в полдень: замеры идут сплошь, но день ещё не
        # кончился. Для страницы это другая оговорка, чем редкие замеры.
        noon = BASE + timedelta(hours=12)
        data = [(BASE + timedelta(minutes=5 * i), 120.0) for i in range(144)]

        day = _daily(data, noon, timedelta(days=1))[-1]

        assert day["coverage"] == 100
        assert day["clipped"] is True
        assert day["partial"] is True

    def test_a_25_hour_day_is_not_partial(self):
        # Белград, 25 октября 2026 — 25-часовые сутки перехода на зимнее
        # время. now — местная полночь 26-го (23:00 UTC: зона уже UTC+1),
        # окно в 49 часов начинается ровно в местную полночь 24-го.
        now = datetime(2026, 10, 25, 23, 0, 0)
        span = timedelta(hours=49)
        data = [(now - span + timedelta(minutes=5 * i), 120.0) for i in range(49 * 12)]

        days = _daily(data, now, span)

        assert len(days) == 2
        long_day = days[1]
        assert long_day["end"] - long_day["start"] == 25 * 3600
        # Ожидание растянуто по фактической длине суток: полный длинный день
        # не наказывается пометкой partial за то, что он длинный.
        assert long_day["count"] == 300
        assert long_day["coverage"] == 100
        assert long_day["partial"] is False

    def test_a_single_reading_day_collapses_its_percentiles(self):
        # Смена сенсора: один замер за сутки. День виден, но не притворяется
        # разбросом — p25 = p50 = p75.
        data = [(BASE + timedelta(hours=12), 137.0)]

        day = _daily(data, BASE + timedelta(days=1), timedelta(days=1))[0]

        assert day["p25"] == day["p50"] == day["p75"] == 137
        assert day["count"] == 1
        assert day["partial"] is True

    def test_a_reading_stamped_exactly_at_a_midnight_now_is_left_out(self):
        # «Сейчас» ровно в местную полночь: замер с меткой в неё принадлежит
        # дню нулевой длины, которого в массиве нет. Он отбрасывается явно,
        # а не теряется в дне, до которого не доходит цикл.
        data = self.full_day(BASE) + [(BASE + timedelta(days=1), 120.0)]

        days = _daily(data, BASE + timedelta(days=1), timedelta(days=1))

        assert len(days) == 1
        assert days[0]["count"] == 288

    def test_a_day_entry_carries_stats_and_percentiles(self):
        day = _daily(self.full_day(BASE), BASE + timedelta(days=1), timedelta(days=1))[0]

        for key in (
            "start", "end", "count", "avg", "min", "max",
            "tir", "below", "above", "cv",
            "p25", "p50", "p75", "coverage", "partial", "clipped",
        ):
            assert key in day, key

    def test_snapshot_names_the_series_kinds(self):
        # Старая страница на новом снимке и новая на старом различаются по
        # kind — он обязан быть у всех серий.
        snapshot = build_snapshot(readings(120, 130), [], BASE + timedelta(hours=1))

        assert snapshot["series"]["day"]["kind"] == "points"
        assert snapshot["series"]["two_days"]["kind"] == "points"
        assert snapshot["series"]["week"]["kind"] == "points"
        assert snapshot["series"]["month"]["kind"] == "daily"
        assert "points" not in snapshot["series"]["month"]
        assert snapshot["series"]["two_weeks"]["kind"] == "points"
        assert snapshot["series"]["two_months"]["kind"] == "daily"
        assert snapshot["series"]["quarter"]["kind"] == "daily"
        assert snapshot["series"]["half_year"]["kind"] == "daily"

    def test_long_ranges_are_not_compared(self):
        # 60, 90 и 180 дней не сравниваются с прошлым периодом — цена выборки
        # (COMPARED_RANGES); две недели сравниваются, как неделя и месяц.
        data = readings(*([120] * 200), step_minutes=5)
        snapshot = build_snapshot(data, [], BASE + timedelta(hours=17))

        assert "prev" in snapshot["stats"]["two_weeks"]
        assert "prev" not in snapshot["stats"]["two_months"]
        assert "prev" not in snapshot["stats"]["quarter"]
        assert "prev" not in snapshot["stats"]["half_year"]

    def test_snapshot_carries_the_day_profile_key(self):
        # Проводка профиля — одна строка в build_snapshot, но без неё он не
        # существует ни для кого. Двух замеров на профиль мало — честный null.
        snapshot = build_snapshot(readings(120, 130), [], BASE + timedelta(hours=1))

        assert "profile" in snapshot
        assert snapshot["profile"] is None

    def test_snapshot_carries_the_nights_key(self):
        # То же про ночи, и с той же оговоркой: пара замеров в час дня — не
        # ночь, и сводка честно отсутствует.
        snapshot = build_snapshot(readings(120, 130), [], BASE + timedelta(hours=1))

        assert "nights" in snapshot
        assert snapshot["nights"] is None

    def test_nights_count_hypoglycaemia_by_the_page_threshold(self):
        # Порог ночной гипогликемии приходит из publish, а не заводится в
        # nights.py заново: «ниже целевого диапазона» на графике и «ночь с
        # гипогликемией» обязаны означать одно число.
        night = [
            (BASE - timedelta(days=1) + timedelta(minutes=5 * i), 120.0)
            for i in range(72)
        ]
        night[40] = (night[40][0], float(TARGET_LOW_MGDL - 1))

        snapshot = build_snapshot(night, [], BASE)

        assert snapshot["nights"]["hypo_mgdl"] == TARGET_LOW_MGDL
        assert snapshot["nights"]["hypo_nights"] == 1


class TestCompare:
    """Окно против предыдущего такого же: дельты, оценка, значимость."""

    WEEK = timedelta(days=7)

    def dense_week(self, value, end=BASE):
        """Неделя с полной плотностью замеров — покрытие заведомо выше порога."""

        return [
            (end - self.WEEK + timedelta(minutes=5 * i), value)
            for i in range(7 * 288)
        ]

    def test_no_previous_period_names_the_reason(self):
        compare = _compare(_stats(readings(120)), None, self.WEEK)

        assert compare == {"days": 7, "count": 0, "reason": "no_data"}

    def test_a_thin_previous_period_is_not_compared(self):
        # «Предыдущего периода нет» и «в нём мало измерений» — разные фразы,
        # и выбирает между ними сборщик, который знает счёт.
        compare = _compare(_stats(readings(120)), _stats(readings(120, 130)), self.WEEK)

        assert compare["reason"] == "thin"
        assert compare["count"] == 2
        assert "avg" not in compare and "tir" not in compare

    def test_a_fallen_average_above_the_target_is_better(self):
        current = _stats(self.dense_week(150.0))
        previous = _stats(self.dense_week(160.0))

        compare = _compare(current, previous, self.WEEK)

        assert compare["reason"] is None
        assert compare["avg"]["was"] == 160.0
        assert compare["avg"]["delta"] == -10.0
        assert compare["avg"]["better"] is True
        assert compare["avg"]["significant"] is True

    def test_an_average_fallen_below_the_target_gets_no_verdict(self):
        # «Меньше — лучше» верно ровно до порога гипогликемии.
        current = _stats(self.dense_week(65.0))
        previous = _stats(self.dense_week(90.0))

        assert _compare(current, previous, self.WEEK)["avg"]["better"] is None

    def test_a_risen_average_gets_no_verdict_either(self):
        # Подъём из гипогликемии — движение к цели, а не провал: оценка
        # ставится только там, где она честная.
        current = _stats(self.dense_week(160.0))
        previous = _stats(self.dense_week(150.0))

        assert _compare(current, previous, self.WEEK)["avg"]["better"] is None

    def test_noise_is_published_but_not_significant(self):
        current = _stats(self.dense_week(150.0))
        previous = _stats(self.dense_week(150.0 + COMPARE_MIN_AVG_MGDL - 1))

        compare = _compare(current, previous, self.WEEK)

        assert compare["avg"]["significant"] is False
        assert compare["tir"]["significant"] is False

    def test_time_in_range_judges_both_directions(self):
        # 150 — в диапазоне, 200 — выше него: сдвиг доли виден в обе стороны.
        good = _stats(self.dense_week(150.0))
        bad = _stats(
            [
                (moment, 200.0 if i % 2 else 150.0)
                for i, (moment, _) in enumerate(self.dense_week(150.0))
            ]
        )

        assert _compare(good, bad, self.WEEK)["tir"]["better"] is True
        assert _compare(bad, good, self.WEEK)["tir"]["better"] is False
        assert (
            abs(_compare(good, bad, self.WEEK)["tir"]["delta"]) >= COMPARE_MIN_TIR_PP
        )

    def test_variability_is_not_compared(self):
        # См. комментарий в _compare: при падающем среднем cv растёт чисто
        # арифметически, и стрелка на нём врала бы.
        current = _stats(self.dense_week(150.0))

        compare = _compare(current, current, self.WEEK)

        assert "cv" not in compare

    def test_snapshot_compares_week_and_month_but_not_hourly_windows(self):
        data = [
            (BASE - timedelta(days=15) + timedelta(minutes=5 * i), 120.0)
            for i in range(15 * 288)
        ]

        snapshot = build_snapshot(data, [], BASE)

        assert "prev" not in snapshot["stats"]["day"]
        assert "prev" not in snapshot["stats"]["two_days"]
        assert snapshot["stats"]["week"]["prev"]["reason"] is None
        # Данных 15 дней: месяц есть, а предыдущего месяца ещё нет.
        assert snapshot["stats"]["month"]["prev"]["reason"] == "no_data"


class TestPublishWindow:
    def test_publish_reads_a_doubled_window(self, tmp_path, monkeypatch):
        """Единственная правка проводки во всех трёх задачах: publish обязан
        читать два максимальных окна, иначе месячное сравнение навсегда
        превращается в «сравнивать не с чем» — без единого внешнего признака.
        """

        captured = {}

        def spy(since, sensor="libre"):
            captured["since"] = since
            return []

        monkeypatch.setattr("publish.readings_since", spy)
        monkeypatch.setattr("publish.journal_since", lambda since: [])
        monkeypatch.setattr("publish.meal_origins_since", lambda since: {})
        monkeypatch.setattr("publish.fingersticks_since", lambda since: [])
        monkeypatch.setattr("publish.last_readings", lambda limit=10, **kw: [])
        monkeypatch.setattr("publish.read_sensor_start", lambda: None)
        monkeypatch.setattr("publish.read_sensor_end", lambda: None)
        monkeypatch.setattr("publish.primary_sensor", lambda: "libre")
        monkeypatch.setattr("publish.sources_overview", lambda: [])
        monkeypatch.setattr("publish.latest_forecast", list)
        monkeypatch.setattr("publish.timezone_history", list)
        monkeypatch.setattr("publish.sensor_starts_since", lambda since: [])

        publish(path=str(tmp_path / "data.json"), last_success=1.0)

        window = datetime.now(timezone.utc).replace(tzinfo=None) - captured["since"]
        # Полугодие (180 дней) длиннее удвоенного месяца (60): оно и задаёт окно.
        assert abs(window - timedelta(days=180)) < timedelta(minutes=5)


class TestTrend:
    def test_no_readings_gives_nothing(self):
        assert _trend([]) is None

    def test_uses_the_latest_reading(self):
        latest = _trend(readings(100, 150, 200))

        assert latest["mgdl"] == 200

    def test_rate_is_per_minute_over_the_trend_window(self):
        # 15 минут, +30 мг/дл на всём окне -> 2 мг/дл в минуту.
        data = readings(100, 130, step_minutes=15)
        latest = _trend(data)

        assert latest["rate"] == pytest.approx(2.0)

    def test_falling_glucose_gives_a_negative_rate(self):
        latest = _trend(readings(200, 100, step_minutes=20))

        assert latest["rate"] < 0

    def test_a_lone_reading_has_no_rate(self):
        # Не с чем сравнивать: скорость неизвестна, а не равна нулю.
        assert _trend(readings(120))["rate"] is None

    def test_readings_inside_the_window_do_not_set_a_rate(self):
        # Оба замера моложе окна тренда — сравнивать по-прежнему не с чем.
        assert _trend(readings(100, 110, step_minutes=1))["rate"] is None


class TestEvents:
    def entry(self, kind, minutes_ago, carbs=None, units=None):
        return (BASE - timedelta(minutes=minutes_ago), kind, carbs, units)

    def test_splits_into_three_lanes(self):
        journal = [
            self.entry("meal", 60, carbs=62.0),
            self.entry("bolus", 75, units=6.0),
            self.entry("basal", 600, units=18.0),
        ]

        lanes = _events(journal, BASE - timedelta(days=1))

        assert len(lanes["meals"]) == 1
        assert len(lanes["bolus"]) == 1
        assert len(lanes["basal"]) == 1
        assert lanes["meals"][0][1] == 62.0

    def test_older_than_the_window_is_dropped(self):
        # Панель событий рисуется только на суточном окне: сотня отметок за
        # месяц сливается в сплошную полосу.
        journal = [self.entry("meal", 60 * 30, carbs=62.0)]

        assert _events(journal, BASE - timedelta(days=1))["meals"] == []

    def test_entry_without_an_amount_is_skipped(self):
        # Столбик нулевой высоты неотличим от отсутствия столбика.
        journal = [self.entry("meal", 60), self.entry("bolus", 60)]

        lanes = _events(journal, BASE - timedelta(days=1))

        assert lanes["meals"] == [] and lanes["bolus"] == []

    def test_unknown_kind_does_not_break_publishing(self):
        # Бот может завести новый вид записи раньше, чем дашборд про него узнает.
        journal = [self.entry("exercise", 60, units=30.0)]

        lanes = _events(journal, BASE - timedelta(days=1))

        assert lanes == {"meals": [], "bolus": [], "basal": [], "pens": []}

    def test_pen_changes_are_listed_with_their_insulin(self):
        # Смена ручки — отметка момента, а не количество: величины у неё нет
        # по построению, и правило «без величины — пропуск» её не касается.
        # Второе слово говорит странице, залить метку или обвести.
        journal = [
            self.entry("pen_basal", 600),
            self.entry("pen_bolus", 60),
        ]

        lanes = _events(journal, BASE - timedelta(days=1))

        assert lanes["pens"] == [
            [unix(BASE - timedelta(minutes=600)), "basal"],
            [unix(BASE - timedelta(minutes=60)), "bolus"],
        ]
        # И не в дорожках уколов: ноль единиц там читался бы как доза.
        assert lanes["bolus"] == [] and lanes["basal"] == []

    def test_pen_change_outside_the_window_is_dropped(self):
        journal = [self.entry("pen_bolus", 60 * 30)]

        assert _events(journal, BASE - timedelta(days=1))["pens"] == []

    def test_snapshot_events_reach_back_two_days(self):
        # Окно «48 часов» заведено ради «а что было ровно сутки назад»:
        # события в снимке обязаны покрывать оба дня, а не только последний.
        # Откат EVENT_WINDOW к суткам оставил бы кнопку на месте, но стёр бы
        # с её холста именно вчерашние еду и дозы.
        journal = [
            self.entry("meal", 60 * 40, carbs=45.0),
            self.entry("meal", 60 * 50, carbs=30.0),
        ]

        events = build_snapshot([], journal, BASE)["events"]

        assert events["meals"] == [[unix(BASE - timedelta(hours=40)), 45.0]]


class TestSugars:
    """Сверки глюкометром — точки поверх кривой, а не ряд и не дорожка.

    В сам ряд сенсора они не подмешиваются: по нему считаются время в
    диапазоне, AGP и ночные сводки, и смесь крови с межклеточной жидкостью
    сделала бы все три числа неправдой.
    """

    def moment(self, seconds_ago: int):
        return BASE - timedelta(seconds=seconds_ago)

    def test_a_reading_becomes_a_point(self):
        snapshot = build_snapshot(
            [], [], BASE, fingersticks=[(self.moment(600), 93.7)]
        )

        assert snapshot["sugars"] == [{"t": unix(self.moment(600)), "mgdl": 93.7}]

    def test_the_sensor_series_stays_untouched(self):
        """Главное свойство: сверка нигде не становится замером. Иначе провал,
        проверенный глюкометром, исчезал бы и из статистики тоже — а он был,
        просто мерил межклеточную жидкость под прижатым сенсором."""

        readings = [(BASE - timedelta(minutes=step), 60.0) for step in range(30, 0, -1)]
        snapshot = build_snapshot(
            readings, [], BASE, fingersticks=[(self.moment(600), 93.7)]
        )

        assert snapshot["stats"]["day"]["count"] == len(readings)
        assert snapshot["stats"]["day"]["max"] == 60.0
        assert all(point[1] == 60 for point in snapshot["series"]["day"]["points"])

    def test_the_week_window_keeps_older_readings(self):
        """Сверки стоят и на недельном окне: шестидневная в снимке, восьмидневной нет."""

        snapshot = build_snapshot(
            [],
            [],
            BASE,
            fingersticks=[
                (self.moment(8 * 24 * 3600), 80.0),
                (self.moment(6 * 24 * 3600), 93.7),
            ],
        )

        assert snapshot["sugars"] == [
            {"t": unix(self.moment(6 * 24 * 3600)), "mgdl": 93.7}
        ]

    def test_no_readings_is_an_empty_list(self):
        """Не отсутствующий ключ: страница читает ``snapshot.sugars`` и на
        ``undefined`` падала бы там, где сверок просто нет."""

        assert build_snapshot([], [], BASE)["sugars"] == []


class TestJournalAbsent:
    """Дашборд обязан пережить отсутствие журнала.

    Таблицу заводит бот, и до его первой выкладки её на сервере нет. Если
    запрос к ней уронит publish(), страница перестанет обновляться — то есть
    выкладка коллектора сломает то, что работало годами.
    """

    def test_missing_table_yields_no_events(self, monkeypatch):
        from sqlalchemy import create_engine

        from database import connection
        from database.queries import journal_since

        # База без единой таблицы — ровно то, что увидит коллектор до бота
        empty = create_engine("sqlite://")
        monkeypatch.setattr(connection, "_engine", lambda: empty)

        assert journal_since(BASE - timedelta(days=1)) == []

    def test_missing_table_yields_no_sugars(self, monkeypatch):
        """Та же терпимость у сверок, и она нужна ещё и в другом случае:
        колонка ``mgdl`` появляется отдельным ALTER, и между выкладкой
        коллектора и этим ALTER запрос обязан вернуть пустоту, а не уронить
        страницу."""

        from sqlalchemy import create_engine

        from database import connection
        from database.queries import fingersticks_since, latest_fingerstick

        empty = create_engine("sqlite://")
        monkeypatch.setattr(connection, "_engine", lambda: empty)

        assert fingersticks_since(BASE - timedelta(days=1)) == []
        assert latest_fingerstick() is None


class TestGmi:
    """GMI считается по своим двум неделям, а не по выбранному на странице окну."""

    EXPECTED_AT_100 = 3.31 + 0.02392 * 100

    # Замер каждые 5 минут — 288 в сутки; покрытие тут меряется временем,
    # и плотность сетки на него не влияет.
    READINGS_PER_DAY = 288

    def fortnight(self, value=100.0):
        count = self.READINGS_PER_DAY * 14
        start = BASE - timedelta(days=14)
        return [(start + timedelta(minutes=5 * i), value) for i in range(count)]

    def test_follows_the_published_formula(self):
        # Bergenstal et al. 2018: GMI = 3.31 + 0.02392 × среднее в мг/дл.
        result = _gmi(self.fortnight(100.0), BASE)

        assert result["value"] == pytest.approx(self.EXPECTED_AT_100, abs=0.05)
        assert result["days"] == 14

    def test_thin_coverage_yields_nothing(self):
        """Расчётный HbA1c по трём дням выглядит так же солидно, как по
        четырнадцати, а означает совсем другое."""

        sparse = self.fortnight()[: self.READINGS_PER_DAY * 3]

        assert _gmi(sparse, BASE) is None

    def test_dense_days_do_not_inflate_coverage(self):
        # Четыре дня минутных замеров из четырнадцати — это 4/14 покрытия,
        # а не «140 %», как выходило при счёте строк вместо времени.
        start = BASE - timedelta(days=4)
        dense = [(start + timedelta(minutes=i), 100.0) for i in range(4 * 1440)]

        assert _gmi(dense, BASE) is None

    def test_readings_older_than_the_window_do_not_count(self):
        # Тысяча измерений по 400 мг/дл сдвинула бы среднее, попади они в расчёт
        old = [
            (BASE - timedelta(days=30) + timedelta(minutes=5 * i), 400.0)
            for i in range(1000)
        ]

        result = _gmi(old + self.fortnight(100.0), BASE)

        assert result["value"] == pytest.approx(self.EXPECTED_AT_100, abs=0.05)

    def test_no_readings(self):
        assert _gmi([], BASE) is None


class TestDbLastSuccess:
    """Отметка в базе — единственная, которую видит рендерер на другом хосте."""

    def test_naive_utc_becomes_epoch_and_not_local_time(self, monkeypatch):
        # Без явной зоны отметка уехала бы на смещение хоста.
        monkeypatch.setattr("publish.read_last_success", lambda: BASE)

        assert _db_last_success() == BASE.replace(tzinfo=timezone.utc).timestamp()

    def test_no_row_means_nothing_to_report(self, monkeypatch):
        monkeypatch.setattr("publish.read_last_success", lambda: None)

        assert _db_last_success() is None


class TestLastSuccessSource:
    """Порядок источников: база, потом прежний снимок, и только потом пусто."""

    @staticmethod
    def _stub_queries(monkeypatch):
        monkeypatch.setattr("publish.readings_since", lambda since, **kw: [])
        monkeypatch.setattr("publish.journal_since", lambda since: [])
        monkeypatch.setattr("publish.meal_origins_since", lambda since: {})
        monkeypatch.setattr("publish.fingersticks_since", lambda since: [])
        monkeypatch.setattr("publish.last_readings", lambda limit=10, **kw: [])
        monkeypatch.setattr("publish.read_sensor_start", lambda: None)
        monkeypatch.setattr("publish.read_sensor_end", lambda: None)
        monkeypatch.setattr("publish.primary_sensor", lambda: "libre")
        monkeypatch.setattr("publish.sources_overview", lambda: [])
        monkeypatch.setattr("publish.latest_forecast", list)
        monkeypatch.setattr("publish.timezone_history", list)
        monkeypatch.setattr("publish.sensor_starts_since", lambda since: [])

    def test_the_database_wins_over_the_previous_snapshot(self, tmp_path, monkeypatch):
        path = tmp_path / "data.json"
        path.write_text('{"collector": {"last_success": 1}}', encoding="utf-8")
        self._stub_queries(monkeypatch)
        monkeypatch.setattr("publish.read_last_success", lambda: BASE)

        publish(path=str(path))

        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["collector"]["last_success"] == int(
            BASE.replace(tzinfo=timezone.utc).timestamp()
        )

    def test_falls_back_to_the_snapshot_while_the_row_is_missing(
        self, tmp_path, monkeypatch
    ):
        # Сборщик ещё не обновлён: без запасного пути пересбор стёр бы отметку.
        path = tmp_path / "data.json"
        path.write_text('{"collector": {"last_success": 1756500000}}', encoding="utf-8")
        self._stub_queries(monkeypatch)
        monkeypatch.setattr("publish.read_last_success", lambda: None)

        publish(path=str(path))

        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["collector"]["last_success"] == 1756500000


class TestStoredLastSuccess:
    """The collector's memory dies with its process; the snapshot's does not."""

    def test_inherits_the_mark_from_the_previous_snapshot(self, tmp_path):
        path = tmp_path / "data.json"
        path.write_text('{"collector": {"last_success": 1756500000}}', encoding="utf-8")

        assert _stored_last_success(str(path)) == 1756500000.0

    def test_missing_file_means_nothing_to_inherit(self, tmp_path):
        assert _stored_last_success(str(tmp_path / "data.json")) is None

    def test_corrupt_or_alien_json_means_nothing_to_inherit(self, tmp_path):
        # Включая истинные, но нечисловые значения: чужой файл не должен
        # ронять каждую публикацию, пока его не поправят руками.
        path = tmp_path / "data.json"
        alien = [
            "{not json",
            '{"collector": null}',
            '{"collector": {"last_success": "yesterday"}}',
            '{"collector": {"last_success": [1, 2]}}',
        ]

        for content in alien:
            path.write_text(content, encoding="utf-8")
            assert _stored_last_success(str(path)) is None, content

    def test_null_mark_stays_null(self, tmp_path):
        # «Сборщик ещё не получал данные» — честное состояние свежей установки,
        # его наследование не должно превращать null в ошибку.
        path = tmp_path / "data.json"
        path.write_text('{"collector": {"last_success": null}}', encoding="utf-8")

        assert _stored_last_success(str(path)) is None


class TestPublishCarryForward:
    def test_standalone_run_keeps_the_previous_mark(self, tmp_path, monkeypatch):
        """Разовый пересбор снимка не должен вешать на живую страницу красное
        «сборщик ещё не получал данные» под свежими цифрами."""

        monkeypatch.setattr("publish.readings_since", lambda since, **kw: [])
        monkeypatch.setattr("publish.journal_since", lambda since: [])
        monkeypatch.setattr("publish.meal_origins_since", lambda since: {})
        monkeypatch.setattr("publish.fingersticks_since", lambda since: [])
        monkeypatch.setattr("publish.last_readings", lambda limit=10, **kw: [])
        monkeypatch.setattr("publish.read_sensor_start", lambda: None)
        monkeypatch.setattr("publish.read_sensor_end", lambda: None)
        monkeypatch.setattr("publish.primary_sensor", lambda: "libre")
        monkeypatch.setattr("publish.sources_overview", lambda: [])
        monkeypatch.setattr("publish.latest_forecast", list)
        monkeypatch.setattr("publish.timezone_history", list)
        monkeypatch.setattr("publish.sensor_starts_since", lambda since: [])
        # Пустая база — то состояние, ради которого наследование и осталось.
        monkeypatch.setattr("publish.read_last_success", lambda: None)

        path = str(tmp_path / "data.json")
        publish(path=path, last_success=1756500000.0)
        publish(path=path)

        with open(path, encoding="utf-8") as handle:
            snapshot = json.load(handle)

        assert snapshot["collector"]["last_success"] == 1756500000

    def test_a_failed_write_leaves_no_half_snapshot_behind(self, tmp_path, monkeypatch):
        """Каталог раздаёт nginx: недописанный снимок в нём остаться не должен."""

        monkeypatch.setattr("publish.readings_since", lambda since, **kw: [])
        monkeypatch.setattr("publish.journal_since", lambda since: [])
        monkeypatch.setattr("publish.meal_origins_since", lambda since: {})
        monkeypatch.setattr("publish.fingersticks_since", lambda since: [])
        monkeypatch.setattr("publish.last_readings", lambda limit=10, **kw: [])
        monkeypatch.setattr("publish.read_sensor_start", lambda: None)
        monkeypatch.setattr("publish.read_sensor_end", lambda: None)
        monkeypatch.setattr("publish.primary_sensor", lambda: "libre")
        monkeypatch.setattr("publish.sources_overview", lambda: [])
        monkeypatch.setattr("publish.latest_forecast", list)
        monkeypatch.setattr("publish.timezone_history", list)
        monkeypatch.setattr("publish.sensor_starts_since", lambda since: [])
        monkeypatch.setattr("publish.read_last_success", lambda: None)

        # Каталог на месте файла: переименовать в него нельзя, и publish
        # свалится уже после того, как временный файл написан.
        target = tmp_path / "data.json"
        target.mkdir()

        with pytest.raises(OSError):
            publish(path=str(target))

        assert [item.name for item in tmp_path.iterdir()] == ["data.json"]


    def test_writes_a_watch_digest_beside_the_snapshot(self, tmp_path, monkeypatch):
        """Часам (GlucoseWatch) — выжимка рядом со снимком, теми же полями."""

        monkeypatch.setattr("publish.readings_since", lambda since, **kw: [])
        monkeypatch.setattr("publish.journal_since", lambda since: [])
        monkeypatch.setattr("publish.meal_origins_since", lambda since: {})
        monkeypatch.setattr("publish.fingersticks_since", lambda since: [])
        monkeypatch.setattr("publish.last_readings", lambda limit=10, **kw: [])
        monkeypatch.setattr("publish.read_sensor_start", lambda: None)
        monkeypatch.setattr("publish.read_sensor_end", lambda: None)
        monkeypatch.setattr("publish.primary_sensor", lambda: "libre")
        monkeypatch.setattr("publish.sources_overview", lambda: [])
        monkeypatch.setattr("publish.latest_forecast", list)
        monkeypatch.setattr("publish.timezone_history", list)
        monkeypatch.setattr("publish.sensor_starts_since", lambda since: [])

        publish(path=str(tmp_path / "data.json"), last_success=1756500000.0)

        snapshot = json.loads((tmp_path / "data.json").read_text(encoding="utf-8"))
        now = json.loads((tmp_path / "now.json").read_text(encoding="utf-8"))

        trimmed = {"series", "nights", "lows", "highs", "analysis"}
        assert set(now) == {
            "generated_at", "collector", "target", "latest", "forecast", "active",
            "events", "sensor", "today", "profile", "gmi",
        } | trimmed
        assert all(now[key] == snapshot[key] for key in now if key not in trimmed)
        # Ряд суток — как в снимке, только без второго датчика (others).
        day = {k: v for k, v in snapshot["series"]["day"].items() if k != "others"}
        assert now["series"] == {"day": day}
        assert now["collector"]["last_success"] == 1756500000


class TestNowTrimming:
    """Часам — те же ключи, что странице, но урезанные до показанного."""

    def snapshot(self):
        midnight = datetime(2026, 10, 11, 17, 0, tzinfo=timezone.utc)  # 00:00 в Новокузнецке
        at = lambda hours: int((midnight + timedelta(hours=hours)).timestamp())
        return {
            "generated_at": at(10),
            "timezone": "Asia/Novokuznetsk",
            "series": {"day": {"points": []}},
            "nights": {
                "counted": 7, "hypo_nights": 4,
                "nights": [{"date": "2026-10-11", "min": 70}, {"date": "2026-10-12", "min": 57, "points": [[1, 2]]}],
            },
            "lows": [{"start": at(-3), "end": at(-2), "min": 60}, {"start": at(2), "end": at(3), "min": 57}],
            "highs": [{"start": at(-1), "end": at(1), "max": 220}],
            "analysis": {
                "targets": {"rise": 50},
                "meals": [{"t": at(k), "carbs": 10.0 * k, "curve": [[0, 1]], "parts": None} for k in range(1, 6)],
            },
            **{key: None for key in ("collector", "target", "latest", "forecast", "active", "events", "sensor", "today", "profile", "gmi")},
        }

    def test_the_last_night_goes_without_its_curve(self):
        now = _now(self.snapshot())

        assert now["nights"]["hypo_nights"] == 4
        assert now["nights"]["nights"] == [{"date": "2026-10-12", "min": 57}]

    def test_episodes_go_from_local_midnight(self):
        now = _now(self.snapshot())

        # Вчерашний провал позади полуночи — не сегодняшний; подъём, начатый
        # до неё и кончившийся после, — сегодняшний.
        assert [item["min"] for item in now["lows"]] == [57]
        assert len(now["highs"]) == 1

    def test_the_last_meals_go_without_curves(self):
        now = _now(self.snapshot())

        meals = now["analysis"]["meals"]
        assert [meal["carbs"] for meal in meals] == [30.0, 40.0, 50.0]
        assert all("curve" not in meal and "parts" not in meal for meal in meals)
        assert now["analysis"]["targets"] == {"rise": 50}


class TestToday:
    # 10:00 UTC — полдень в Белграде (UTC+2), полночь — 22:00 UTC накануне.
    NOW = datetime(2026, 10, 11, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    MIDNIGHT = NOW - timedelta(hours=12)

    def readings(self):
        """Вечерний час накануне ниже диапазона, дальше ровно 100."""

        evening = [(self.MIDNIGHT - timedelta(hours=1) + timedelta(minutes=5 * i), 50.0) for i in range(12)]
        today = [(self.MIDNIGHT + timedelta(minutes=5 * i), 100.0) for i in range(144)]
        return evening + today

    def test_counts_from_local_midnight(self):
        """Часам — сутки от местной полуночи, а не скользящие 24 часа:
        вечерний провал вчера в «сегодня» не попадает."""

        snapshot = build_snapshot(self.readings(), [], self.NOW)

        assert snapshot["today"]["tir"] == 100
        assert snapshot["today"]["below"] == 0
        assert snapshot["stats"]["day"]["below"] > 0

    def test_follows_the_zone_the_person_is_in(self):
        """Полночь — по поясу из бота: в Москве (UTC+3) сутки начались
        часом раньше, и вчерашний час уже «сегодня»."""

        zones = [(self.NOW - timedelta(days=30), "Europe/Moscow")]
        snapshot = build_snapshot(self.readings(), [], self.NOW, zones=zones)

        assert snapshot["today"]["below"] > 0


class TestCurrentZone:
    def test_the_snapshot_slices_days_in_the_zone_from_the_bot(self):
        """Пояс показа — текущий из бота: страница и часы подписывают местный
        день по нему, и сутки месяца режутся по местной полуночи."""

        from zoneinfo import ZoneInfo

        now = datetime(2026, 10, 11, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None)
        readings = [(now - timedelta(minutes=5 * i), 120.0) for i in range(3 * 288)]
        zones = [(now - timedelta(days=5), "Asia/Novokuznetsk")]

        snapshot = build_snapshot(readings, [], now, zones=zones)

        assert snapshot["timezone"] == "Asia/Novokuznetsk"
        days = [day for day in snapshot["series"]["month"]["days"] if day["count"]]
        boundary = datetime.fromtimestamp(days[1]["start"], tz=ZoneInfo("Asia/Novokuznetsk"))
        assert (boundary.hour, boundary.minute) == (0, 0)


class TestUnknownZone:
    def test_an_unknown_zone_publishes_the_fallback_name(self):
        """Пояс, которого нет в tzdata, откатывается на DISPLAY_TZ — и в снимок
        уходит он, а не сырое имя: на нём страница падала бы в Intl."""

        from daytime import DISPLAY_TZ

        now = datetime(2026, 10, 11, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None)
        readings = [(now - timedelta(minutes=5 * i), 120.0) for i in range(288)]
        zones = [(now - timedelta(days=1), "Mars/Olympus")]

        assert build_snapshot(readings, [], now, zones=zones)["timezone"] == DISPLAY_TZ


class TestStandaloneEntryPoint:
    """The documented one-off rebuild has to start.

    Всё остальное здесь — чистые функции, и они оставались зелёными всё то
    время, пока `python publish.py` падал на незаданных настройках: сломана
    была обвязка ``__main__``, которой ни один тест не касался. Поэтому запуск
    проверяется как запуск — подпроцессом.
    """

    SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "publish.py"
    DOTENV = SCRIPT.parent / ".env"

    # Настройки без окружения может дать только .env — в этом и проверка.
    # Найти его подменой переменных нельзя: dotenv ищет файл рядом с модулем,
    # поэтому «а если .env нет» проверяется пропуском, а не подделкой.
    @pytest.mark.skipif(
        not DOTENV.is_file(), reason="проверяет чтение .env, а его здесь нет"
    )
    def test_it_reads_dotenv_without_exported_variables(self, tmp_path):
        """Команда из README запускается без единой экспортированной переменной.

        Адрес базы задан здесь — заведомо мёртвый порт, чтобы прогон тестов не
        ходил в настоящую базу и не зависел от сети. Пользователя, пароль и имя
        базы взять неоткуда, кроме .env, — в этом и проверка: без него запуск
        падал бы на незаданных настройках, а не на отказе в соединении.
        PUBLISH_PATH уводит запись в temp, подальше от снимка, который раздаёт
        nginx.
        """

        result = subprocess.run(
            [sys.executable, str(self.SCRIPT)],
            env={
                "PATH": os.environ["PATH"],
                "PUBLISH_PATH": str(tmp_path / "snapshot.json"),
                "MYSQL_HOST": "127.0.0.1",
                "MYSQL_PORT": "1",
            },
            capture_output=True,
            text=True,
            timeout=60,
            # Упереться в недоступную базу — законный исход: проверяется не
            # успех пересборки, а то, что настройки нашлись.
            check=False,
        )

        assert "MYSQL_USER, MYSQL_PASSWORD" not in result.stderr


class TestForecast:
    def rows(self, made_at):
        return [(made_at, 30, 131.4, "hgb_ctx"), (made_at, 60, 142.6, "hgb_ctx")]

    def test_fresh_rows_become_absolute_points(self):
        made_at = BASE
        snapshot = _forecast(self.rows(made_at), BASE + timedelta(minutes=3))
        assert snapshot["made_at"] == unix(made_at)
        assert snapshot["model"] == "hgb_ctx"
        # Горизонты сложены со своей точкой здесь, а не на странице; мг/дл
        # округлены до целого, как у кривой.
        assert snapshot["points"] == [
            [unix(made_at + timedelta(minutes=30)), 131],
            [unix(made_at + timedelta(minutes=60)), 143],
        ]

    def test_points_follow_horizon_order_whatever_the_row_order(self):
        made_at = BASE
        rows = list(reversed(self.rows(made_at)))
        points = _forecast(rows, BASE)["points"]
        assert [t for t, _ in points] == sorted(t for t, _ in points)

    def test_a_stale_forecast_is_not_published(self):
        # Старше порога — ключа нет вовсе, и страница рисует линейный хвост:
        # пометка «устарел» обязывала бы страницу её читать, а отсутствие — нет.
        made_at = BASE
        assert _forecast(self.rows(made_at), BASE + FORECAST_MAX_AGE + timedelta(seconds=1)) is None
        assert _forecast(self.rows(made_at), BASE + FORECAST_MAX_AGE) is not None

    def test_no_rows_means_no_forecast(self):
        assert _forecast([], BASE) is None

    def test_lower_bound_rides_along_with_the_forecast(self):
        made_at = BASE
        snapshot = _forecast(self.rows(made_at), BASE, [(60, 88.6), (30, 101.2)])
        assert snapshot["lower"] == [
            [unix(made_at + timedelta(minutes=30)), 101],
            [unix(made_at + timedelta(minutes=60)), 89],
        ]

    def test_no_bounds_means_no_lower_key(self):
        # Без ключа страница предупреждает прямой по скорости, как прежде.
        assert "lower" not in _forecast(self.rows(BASE), BASE)
        assert "lower" not in _forecast(self.rows(BASE), BASE, [])

    def test_bounds_without_a_forecast_are_not_published(self):
        assert _forecast([], BASE, [(30, 100.0)]) is None

    def test_snapshot_carries_the_key_either_way(self):
        now = BASE + timedelta(hours=1)
        without = build_snapshot(readings(120, 130), [], now)
        assert without["forecast"] is None
        with_rows = build_snapshot(
            readings(120, 130), [], now, forecast_rows=self.rows(now - timedelta(minutes=2))
        )
        assert with_rows["forecast"]["points"][0][1] == 131


class TestOtherSensors:
    """Второй датчик — кривой на почасовых окнах, без своих метрик."""

    def snapshot(self):
        now = BASE + timedelta(hours=2)
        primary = [(BASE + timedelta(minutes=5 * i), 120.0) for i in range(24)]
        other = [(BASE + timedelta(minutes=5 * i), 140.0) for i in range(24)]
        return build_snapshot(
            primary,
            [],
            now,
            primary="libre",
            sources=[("libre", "Libre", True, now), ("ottai", "Ottai", False, now)],
            others=[("ottai", "Ottai", other)],
        )

    def test_others_ride_on_the_curve_windows(self):
        snapshot = self.snapshot()
        series = snapshot["series"]

        for name in ("day", "two_days", "week", "two_weeks"):
            assert [other["sensor"] for other in series[name]["others"]] == ["ottai"]
            assert series[name]["others"][0]["points"]
        # С месяца серия по дням — второй кривой там нет.
        assert "others" not in series["month"]
        assert "other_curves" not in snapshot

    def test_heavy_part_stays_untouched(self):
        # Тяжёлая часть живёт в кеше: слияние не должно дописывать в неё кривые.
        now = BASE + timedelta(hours=2)
        primary = [(BASE + timedelta(minutes=5 * i), 120.0) for i in range(24)]
        other = [(BASE + timedelta(minutes=5 * i), 140.0) for i in range(24)]
        heavy = build_heavy(primary, [], now)
        live = build_live(primary, [], now, others=[("ottai", "Ottai", other)])

        merge_snapshot(heavy, live)

        assert "others" not in heavy["series"]["week"]

    def test_metrics_come_from_the_primary_alone(self):
        stats = self.snapshot()["stats"]["day"]

        # 120 у основного, 140 у второго: среднее — ровно основное.
        assert stats["avg"] == 120.0
        assert stats["max"] == 120
        assert stats["count"] == 24

    def test_the_collector_block_names_the_primary_and_every_source(self):
        collector = self.snapshot()["collector"]

        assert collector["primary"] == "libre"
        assert set(collector["sources"]) == {"libre", "ottai"}
        assert collector["sources"]["ottai"]["label"] == "Ottai"


def test_the_watch_digest_carries_no_second_sensor():
    from publish import _now

    snapshot = TestOtherSensors().snapshot()
    digest = _now(snapshot)

    assert "others" not in digest["series"]["day"]
    # Полный снимок при этом свой ряд не теряет.
    assert snapshot["series"]["day"]["others"]


class TestSensorCards:
    """Карточка сенсора по каждому датчику, пока их два."""

    now = BASE + timedelta(days=8)

    def build(self, primary="libre", first_seen=None):
        week = [(self.now - timedelta(minutes=5 * i), 120.0) for i in range(7 * 288)][::-1]
        young = [item for item in week if item[0] >= self.now - timedelta(days=1)]
        other = ("ottai", "Ottai", young) if primary == "libre" else ("libre", "Libre", week)
        main = week if primary == "libre" else young
        return build_snapshot(
            main,
            [],
            self.now,
            primary=primary,
            sources=[("libre", "Libre", primary == "libre", self.now), ("ottai", "Ottai", primary == "ottai", self.now)],
            others=[other],
            sensor_started=self.now - timedelta(days=9) if primary == "libre" else None,
            sensor_ends=self.now + timedelta(days=6) if primary == "libre" else None,
            marks={"libre": (self.now - timedelta(days=9), self.now + timedelta(days=6))},
            first_seen=first_seen,
        )

    def test_one_sensor_gives_no_list(self):
        snapshot = build_snapshot([(BASE, 120.0)], [], BASE + timedelta(minutes=1))

        assert snapshot["sensors"] == []

    def test_primary_first_then_the_other(self):
        cards = self.build()["sensors"]

        assert [(card["sensor"], card["primary"]) for card in cards] == [("libre", True), ("ottai", False)]
        assert cards[0]["label"] == "Libre" and cards[1]["label"] == "Ottai"

    def test_a_young_sensor_counts_from_its_first_point(self):
        first = self.now - timedelta(days=1)
        cards = self.build(first_seen={"libre": BASE - timedelta(days=90), "ottai": first})

        ottai = cards["sensors"][1]
        assert ottai["since"] == int(first.replace(tzinfo=timezone.utc).timestamp())
        assert ottai["coverage"] > 99
        # Без даты первой точки та же неделя выглядела бы на шесть седьмых пустой.
        unclipped = self.build()["sensors"][1]
        assert unclipped["since"] is None
        assert unclipped["coverage"] < 20

    def test_libre_keeps_its_lifetime_when_ottai_is_primary(self):
        cards = self.build(primary="ottai")["sensors"]

        libre = next(card for card in cards if card["sensor"] == "libre")
        ottai = next(card for card in cards if card["sensor"] == "ottai")
        assert libre["started"] is not None and libre["lifetime_days"] == 15
        assert ottai["started"] is None and ottai["primary"] is True

    def test_only_the_primary_carries_a_meter_bias(self):
        cards = self.build()["sensors"]

        assert cards[1]["bias"] is None

    def test_a_sensor_first_seen_right_now_does_not_divide_by_zero(self):
        cards = self.build(first_seen={"ottai": self.now})["sensors"]

        assert cards[1]["coverage"] is not None

    def test_the_watch_digest_does_not_carry_the_list(self):
        from publish import _now

        assert "sensors" not in _now(self.build())


def test_a_typed_in_lifetime_reaches_the_other_card():
    now = BASE + timedelta(days=2)
    other = [(now - timedelta(minutes=5 * i), 110.0) for i in range(100)][::-1]
    started = now - timedelta(days=1)
    snapshot = build_snapshot(
        other,
        [],
        now,
        primary="libre",
        sources=[("libre", "Libre", True, now), ("ottai", "Ottai", False, now)],
        others=[("ottai", "Ottai", other)],
        marks={"ottai": (started, started + timedelta(days=14))},
    )

    ottai = snapshot["sensors"][1]
    assert ottai["lifetime_days"] == 14
    assert ottai["started"] == int(started.replace(tzinfo=timezone.utc).timestamp())


class TestPatched:
    """Молчание основного датчика в длинных окнах закрывает второй."""

    @staticmethod
    def run(start, count, mgdl):
        return [(start + timedelta(minutes=5 * i), mgdl) for i in range(count)]

    def test_history_before_the_primary_comes_from_the_other(self):
        libre = self.run(BASE, 288, 120.0)
        ottai = self.run(BASE + timedelta(days=1), 288, 140.0)

        merged = _patched(ottai, [libre])

        # Последняя точка Libre — в пяти минутах от первой Ottai, это уже стык.
        assert merged == libre[:-1] + ottai

    def test_where_both_write_the_primary_wins(self):
        libre = self.run(BASE, 100, 120.0)
        ottai = self.run(BASE + timedelta(minutes=2), 100, 140.0)

        assert _patched(ottai, [libre]) == ottai

    def test_a_long_silence_is_filled_short_one_is_not(self):
        # Час молчания основного — закрывается; пропуск в 10 минут — нет.
        primary = self.run(BASE, 12, 140.0) + self.run(BASE + timedelta(hours=2), 12, 140.0)
        other = self.run(BASE, 24, 120.0)

        merged = _patched(primary, [other])
        filled = [item for item in merged if item[1] == 120.0]

        assert filled
        assert all(BASE + timedelta(minutes=55) < moment < BASE + timedelta(hours=2) for moment, _ in filled)
        short = primary[:12] + self.run(BASE + timedelta(minutes=65), 12, 140.0)
        assert _patched(short, [other]) == short


def test_publish_keeps_libre_history_when_ottai_is_primary(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    libre = [(now - timedelta(days=40) + timedelta(minutes=15 * i), 120.0) for i in range(96 * 30)]
    ottai = [(now - timedelta(days=10) + timedelta(minutes=15 * i), 140.0) for i in range(96 * 10)]

    monkeypatch.setattr(
        "publish.readings_since",
        lambda since, sensor="libre": [item for item in (ottai if sensor == "ottai" else libre) if item[0] >= since],
    )
    monkeypatch.setattr("publish.journal_since", lambda since: [])
    monkeypatch.setattr("publish.meal_origins_since", lambda since: {})
    monkeypatch.setattr("publish.fingersticks_since", lambda since: [])
    monkeypatch.setattr("publish.last_readings", lambda limit=10, **kw: [])
    monkeypatch.setattr("publish.read_sensor_start", lambda: None)
    monkeypatch.setattr("publish.read_sensor_end", lambda: None)
    monkeypatch.setattr("publish.sensor_marks", lambda sensor: (None, None))
    monkeypatch.setattr("publish.primary_sensor", lambda: "ottai")
    monkeypatch.setattr(
        "publish.sources_overview",
        lambda: [("libre", "Libre", False, now), ("ottai", "Ottai", True, now)],
    )
    monkeypatch.setattr("publish.first_readings", lambda: {})
    monkeypatch.setattr("publish.latest_forecast", list)
    monkeypatch.setattr("publish.timezone_history", list)
    monkeypatch.setattr("publish.sensor_starts_since", lambda since: [])

    path = tmp_path / "data.json"
    publish(path=str(path), last_success=1.0)
    snapshot = json.loads(path.read_text())

    month = snapshot["series"]["month"]["days"]
    assert sum(1 for day in month if day["count"]) >= 28
    # Сутки — по-прежнему только основной датчик.
    assert snapshot["stats"]["day"]["avg"] == 140.0
