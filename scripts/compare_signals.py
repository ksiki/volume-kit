"""Offline-сравнение сигналов OI & Delta Regime (Фаза 2, без Qt).

Использует реальные данные ``OIRegimeFetcher`` + ``analyze_frame`` и печатает
компактную сводную таблицу в stdout, а детальный CSV (UTF-8-sig) сохраняет в
``OUTPUT_DIR`` (см. ``app/core/paths.py``).

Разделы отчёта:
1. Поглощение v1 vs v2: N и медианные MFE / MAE / Close на горизонтах 3/6/12.
2. Зоны «М-бар +» в разрезе подтипов (flat / initiative / climax): N и
   медианные MFE / MAE / Close от бара завершения зоны (направленно: L+ — вверх,
   S+ — зеркально вниз).
3. Чувствительность к ``OI_Z_SCALE_FLOOR_FRAC`` (0.0 / 0.10 / 0.15 / 0.25):
   число аномалий и медианная отработка.

Пример запуска::

    python scripts/compare_signals.py --symbol BTCUSDT --tfs 15m,1h
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import AppSettings, get_config_service  # noqa: E402
from app.core.paths import OUTPUT_DIR  # noqa: E402
from app.services.oi_regime.engine import analyze_frame  # noqa: E402
from app.services.oi_regime.fetcher import (  # noqa: E402
    OIRegimeFetcher,
    RawRegimeData,
    align_raw,
)
from app.services.oi_regime.models import (  # noqa: E402
    CandleBar,
    RegimeBundle,
    RegimeParams,
)
from app.services.oi_regime.setups import trade_extremes  # noqa: E402

HORIZONS: tuple[int, ...] = (3, 6, 12)
FLOOR_VARIANTS: tuple[float, ...] = (0.0, 0.10, 0.15, 0.25)
SUBTYPES: tuple[str, ...] = ("flat", "initiative", "climax")

_TF_STEP_MS: dict[str, int] = {
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
}
_THIRTY_DAYS_MS = 30 * 86_400_000
_PRESET_THRESHOLDS: dict[str, tuple[float, float]] = {
    "strict": (2.5, 2.0),
    "standard": (2.0, 1.5),
    "sensitive": (1.5, 1.2),
}
_DEFAULT_TF_PROFILES: dict[str, tuple[int, str]] = {
    "5m": (288, "strict"),
    "15m": (96, "standard"),
    "1h": (72, "strict"),
    "4h": (42, "standard"),
}


# ==================== ПАРАМЕТРЫ ====================


def _resolve_tf(settings: AppSettings, tf: str) -> tuple[int, float, float]:
    """(окно, порог OI, порог Δ) для ТФ без импорта Qt-зависимого пакета tools."""
    profile = settings.oi_tf_profiles.get(tf)
    if profile is not None:
        window, preset = int(profile.z_window), str(profile.preset)
    else:
        window, preset = _DEFAULT_TF_PROFILES.get(
            tf, (int(settings.oi_z_window), "standard")
        )
    if settings.oi_tf_auto_profile:
        toi, td = _PRESET_THRESHOLDS.get(preset, _PRESET_THRESHOLDS["standard"])
        z_window = window
    else:
        z_window = int(settings.oi_z_window)
        toi = float(settings.oi_threshold_oi)
        td = float(settings.oi_threshold_delta)
    override = settings.oi_tf_profile_overrides.get(tf)
    if override:
        if "z_window" in override:
            z_window = int(round(float(override["z_window"])))
        if "threshold_oi" in override:
            toi = float(override["threshold_oi"])
        if "threshold_delta" in override:
            td = float(override["threshold_delta"])
    return int(z_window), float(toi), float(td)


def _build_params(
    settings: AppSettings, tf: str, depth: int, **overrides: Any
) -> RegimeParams:
    z_window, threshold_oi, threshold_delta = _resolve_tf(settings, tf)
    values: dict[str, Any] = {
        "timeframe": tf,
        "z_window": z_window,
        "threshold_oi": threshold_oi,
        "threshold_delta": threshold_delta,
        "absorption_close_ratio": settings.oi_absorption_close_ratio,
        "absorption_min_z_delta": settings.oi_absorption_min_z_delta,
        "absorption_effort_range_ratio": settings.oi_absorption_effort_range_ratio,
        "absorption_mode": settings.oi_absorption_mode,
        "absorption_effort_atr": settings.oi_absorption_effort_atr,
        "spot_sync_min_z": settings.oi_spot_sync_min_z,
        "spot_div_min_z": settings.oi_spot_div_min_z,
        "spot_dead_max_z": settings.oi_spot_dead_max_z,
        "spot_dead_extreme_oi_z": settings.oi_spot_dead_extreme_oi_z,
        "multi_bar_window": settings.oi_multi_bar_window,
        "multi_bar_threshold_oi": settings.oi_multi_bar_threshold_oi,
        "multi_bar_threshold_delta": settings.oi_multi_bar_threshold_delta,
        "trap_level_min_z": settings.oi_trap_level_min_z,
        "use_bybit": settings.oi_use_bybit,
        "use_okx": settings.oi_use_okx,
        "visible_bars": depth,
        "tz_offset_hours": settings.tz_offset_hours,
        "z_scale_floor_frac": settings.oi_z_scale_floor_frac,
        "outcome_horizons": settings.oi_outcome_horizons,
    }
    values.update(overrides)
    return RegimeParams(**values)


def _auto_depth(tf: str) -> int:
    """Глубина, покрывающая доступное 30-дневное окно OI Binance (200…3000)."""
    step_ms = _TF_STEP_MS.get(tf, 3_600_000)
    return int(max(200, min(3000, _THIRTY_DAYS_MS // step_ms)))


# ==================== РАСЧЁТ ОТРАБОТКИ ====================


def _median(values: list[float]) -> float | None:
    clean = [float(v) for v in values if np.isfinite(float(v))]
    if not clean:
        return None
    return float(np.median(clean))


def _eval_signals(
    bars: list[CandleBar],
    signals: list[tuple[int, int]],
    horizons: tuple[int, ...] = HORIZONS,
) -> dict[int, dict[str, Any]]:
    """MFE / MAE / Close в % на горизонтах.

    ``signals`` — список ``(bar_index, direction)``: ``direction = 1`` — LONG
    (движение вверх благоприятно); ``-1`` — SHORT (движение вниз благоприятно,
    зеркальная оценка для шорт-наборов). Для обоих направлений строго
    выполняется ``MFE >= 0`` и ``MAE <= 0`` (см. ``setups.trade_extremes``).
    """
    result: dict[int, dict[str, Any]] = {}
    total = len(bars)
    for horizon in horizons:
        mfe: list[float] = []
        mae: list[float] = []
        closes: list[float] = []
        for pos, direction in signals:
            if pos < 0 or pos >= total or pos + horizon >= total:
                continue
            base_bar = bars[pos]
            if base_bar.is_live or base_bar.close <= 0:
                continue
            window = bars[pos + 1 : pos + horizon + 1]
            if len(window) < horizon or any(item.is_live for item in window):
                continue
            base = base_bar.close
            side = "SHORT" if direction < 0 else "LONG"
            tri = trade_extremes(
                base,
                side,
                max(float(item.high) for item in window),
                min(float(item.low) for item in window),
                float(window[-1].close),
            )
            if tri is None:
                continue
            mfe.append(tri[0])
            mae.append(tri[1])
            closes.append(tri[2])
        result[horizon] = {
            "n": len(mfe),
            "mfe": _median(mfe),
            "mae": _median(mae),
            "close": _median(closes),
        }
    return result


def _absorption_signals(bundle: RegimeBundle) -> list[tuple[int, int]]:
    return [
        (pos, 1)
        for pos, bar in enumerate(bundle.bars)
        if bar.is_absorption
        and not bar.is_live
        and not bar.is_warmup
        and bar.has_oi
    ]


def _anomaly_signals(bundle: RegimeBundle) -> list[tuple[int, int]]:
    return [
        (pos, 1)
        for pos, bar in enumerate(bundle.bars)
        if bar.is_anomaly
        and not bar.is_live
        and not bar.is_warmup
        and bar.has_oi
    ]


def _zone_signals(
    bundle: RegimeBundle, subtype: str
) -> tuple[list[tuple[int, int]], int, int]:
    signals: list[tuple[int, int]] = []
    long_count = 0
    short_count = 0
    for zone in bundle.multi_zones:
        if zone.subtype != subtype:
            continue
        if zone.regime_key == "LONG_BUILD":
            signals.append((zone.end_index, 1))
            long_count += 1
        elif zone.regime_key == "SHORT_BUILD":
            signals.append((zone.end_index, -1))
            short_count += 1
    return signals, long_count, short_count


def _analyze(raw: RawRegimeData, params: RegimeParams, symbol: str) -> RegimeBundle:
    aligned = align_raw(raw, params)
    return analyze_frame(
        aligned,
        params,
        symbol,
        fetched_at_ms=raw.fetched_at_ms,
        step_ms=raw.step_ms,
    )


# ==================== ФОРМАТИРОВАНИЕ ====================


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:+.2f}"


def _print_table(title: str, headers: list[str], rows: list[list[str]]) -> None:
    print(f"\n=== {title} ===")
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            if idx < len(widths):
                widths[idx] = max(widths[idx], len(cell))
    print(" | ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    print("-+-".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        print(" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))


def _parse_tfs(raw: str) -> list[str]:
    tfs = [part.strip().lower() for part in re.split(r"[,;\s]+", raw) if part.strip()]
    return tfs or ["15m", "1h"]


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - необязательная настройка консоли
        pass

    parser = argparse.ArgumentParser(
        description="Offline-сравнение сигналов OI & Delta Regime (v1/v2, подтипы М-бар, floor Z)"
    )
    parser.add_argument("--symbol", default="BTCUSDT", help="Тикер (по умолчанию BTCUSDT)")
    parser.add_argument(
        "--tfs",
        default="15m,1h",
        help="Таймфреймы через запятую (по умолчанию 15m,1h)",
    )
    parser.add_argument(
        "--depth",
        type=int,
        default=0,
        help="Глубина баров (200…3000); 0 — авто (30 дней OI по ТФ)",
    )
    args = parser.parse_args(argv)

    symbol = str(args.symbol).strip().upper()
    tfs = _parse_tfs(args.tfs)
    settings = get_config_service().current
    fetcher = OIRegimeFetcher()

    csv_rows: list[dict[str, Any]] = []
    abs_table: list[list[str]] = []
    zone_table: list[list[str]] = []
    floor_table: list[list[str]] = []

    for tf in tfs:
        depth = int(max(200, min(3000, args.depth))) if args.depth > 0 else _auto_depth(tf)
        base_params = _build_params(settings, tf, depth)
        print(
            f"\n[{symbol} {tf}] загрузка истории: глубина {depth} бар "
            f"(окно Z={base_params.z_window}, пороги "
            f"{base_params.threshold_oi:.1f}/{base_params.threshold_delta:.1f})...",
            flush=True,
        )
        try:
            raw = fetcher.fetch_full(symbol, base_params)
        except Exception as exc:  # noqa: BLE001 - отчёт не должен падать целиком
            print(f"[{symbol} {tf}] ОШИБКА загрузки: {exc}", flush=True)
            continue
        for warning in raw.warnings[:6]:
            print(f"  ! {warning}", flush=True)

        # ---- 1. Поглощение v1 vs v2 ----
        for mode in ("v1", "v2"):
            params = replace(base_params, absorption_mode=mode)
            bundle = _analyze(raw, params, symbol)
            signals = _absorption_signals(bundle)
            metrics = _eval_signals(bundle.bars, signals)
            print(f"[{symbol} {tf}] поглощение {mode}: N={len(signals)}", flush=True)
            for horizon in HORIZONS:
                item = metrics[horizon]
                abs_table.append(
                    [
                        tf,
                        mode,
                        str(horizon),
                        str(len(signals)),
                        str(item["n"]),
                        _fmt_pct(item["mfe"]),
                        _fmt_pct(item["mae"]),
                        _fmt_pct(item["close"]),
                    ]
                )
                csv_rows.append(
                    {
                        "section": "absorption",
                        "symbol": symbol,
                        "tf": tf,
                        "variant": mode,
                        "group": "ABSORPTION",
                        "horizon": horizon,
                        "signal_count": len(signals),
                        "n": item["n"],
                        "mfe_pct": item["mfe"],
                        "mae_pct": item["mae"],
                        "close_pct": item["close"],
                        "direction": "raw",
                        "extra": "",
                    }
                )

        # ---- 2. Подтипы М-бар зон набора ----
        bundle_base = _analyze(raw, base_params, symbol)
        for subtype in SUBTYPES:
            signals, long_count, short_count = _zone_signals(bundle_base, subtype)
            metrics = _eval_signals(bundle_base.bars, signals)
            print(
                f"[{symbol} {tf}] М-бар подтип {subtype}: N={len(signals)} "
                f"(L+={long_count}, S+={short_count})",
                flush=True,
            )
            for horizon in HORIZONS:
                item = metrics[horizon]
                zone_table.append(
                    [
                        tf,
                        subtype,
                        str(horizon),
                        str(len(signals)),
                        f"{long_count}/{short_count}",
                        str(item["n"]),
                        _fmt_pct(item["mfe"]),
                        _fmt_pct(item["mae"]),
                        _fmt_pct(item["close"]),
                    ]
                )
                csv_rows.append(
                    {
                        "section": "multi_bar_subtype",
                        "symbol": symbol,
                        "tf": tf,
                        "variant": subtype,
                        "group": "LONG_BUILD+SHORT_BUILD",
                        "horizon": horizon,
                        "signal_count": len(signals),
                        "n": item["n"],
                        "mfe_pct": item["mfe"],
                        "mae_pct": item["mae"],
                        "close_pct": item["close"],
                        "direction": f"L+={long_count},S+={short_count}",
                        "extra": "L+ вверх, S+ зеркально вниз",
                    }
                )

        # ---- 3. Чувствительность к OI_Z_SCALE_FLOOR_FRAC ----
        for floor in FLOOR_VARIANTS:
            params = replace(base_params, z_scale_floor_frac=floor)
            bundle = _analyze(raw, params, symbol)
            signals = _anomaly_signals(bundle)
            metrics = _eval_signals(bundle.bars, signals)
            print(
                f"[{symbol} {tf}] floor={floor:.2f}: аномалий {len(signals)}",
                flush=True,
            )
            horizon = 6
            item = metrics[horizon]
            floor_table.append(
                [
                    tf,
                    f"{floor:.2f}",
                    str(len(signals)),
                    str(item["n"]),
                    _fmt_pct(item["mfe"]),
                    _fmt_pct(item["mae"]),
                    _fmt_pct(item["close"]),
                ]
            )
            for h in HORIZONS:
                h_item = metrics[h]
                csv_rows.append(
                    {
                        "section": "z_scale_floor",
                        "symbol": symbol,
                        "tf": tf,
                        "variant": f"floor={floor:.2f}",
                        "group": "ANOMALY",
                        "horizon": h,
                        "signal_count": len(signals),
                        "n": h_item["n"],
                        "mfe_pct": h_item["mfe"],
                        "mae_pct": h_item["mae"],
                        "close_pct": h_item["close"],
                        "direction": "raw",
                        "extra": f"floor={floor:.2f}",
                    }
                )

    _print_table(
        "1. Поглощение v1 vs v2 (медиана %, сырые MFE/MAE/Close)",
        ["TF", "Режим", "H", "Сигналов", "N", "MFE%", "MAE%", "Close%"],
        abs_table,
    )
    _print_table(
        "2. Зоны «М-бар +» по подтипам (направленно: L+ LONG, S+ SHORT; MFE>=0, MAE<=0)",
        ["TF", "Подтип", "H", "Зон", "L+/S+", "N", "MFE%", "MAE%", "Close%"],
        zone_table,
    )
    _print_table(
        "3. Чувствительность к OI_Z_SCALE_FLOOR_FRAC (аномалии, горизонт 6 бар)",
        ["TF", "Floor", "Аномалий", "N", "MFE%", "MAE%", "Close%"],
        floor_table,
    )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = OUTPUT_DIR / f"compare_signals_{symbol}_{stamp}.csv"
    fieldnames = [
        "section",
        "symbol",
        "tf",
        "variant",
        "group",
        "horizon",
        "signal_count",
        "n",
        "mfe_pct",
        "mae_pct",
        "close_pct",
        "direction",
        "extra",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in csv_rows:
            writer.writerow(row)
    print(f"\nДетальный CSV сохранён: {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
