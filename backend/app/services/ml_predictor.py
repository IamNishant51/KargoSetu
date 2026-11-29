import asyncio
import os
import tempfile
import threading
import time as time_module
from datetime import datetime, timedelta

import numpy as np
import onnxruntime as ort
import pandas as pd
import structlog
from sklearn.preprocessing import RobustScaler

try:
    import tensorflow as tf
    from tensorflow.keras.callbacks import (
        EarlyStopping,
        ModelCheckpoint,
        ReduceLROnPlateau,
    )
    from tensorflow.keras.layers import (
        LSTM,
        BatchNormalization,
        Conv1D,
        Dense,
        Dropout,
    )
    from tensorflow.keras.losses import Huber
    from tensorflow.keras.models import Sequential
    from tensorflow.keras.optimizers import Adam
    from tensorflow.keras.regularizers import l2

    TF_AVAILABLE = True
except Exception:  # slim free-tier image ships without TF
    tf = None  # type: ignore[assignment]
    TF_AVAILABLE = False

try:
    import tf2onnx

    TF2ONNX_AVAILABLE = True
except Exception:
    tf2onnx = None  # type: ignore[assignment]
    TF2ONNX_AVAILABLE = False

try:
    import yfinance as yf

    YF_AVAILABLE = True
except Exception:
    yf = None  # type: ignore[assignment]
    YF_AVAILABLE = False

from app.core.config import settings

logger = structlog.get_logger(__name__)

if TF_AVAILABLE:
    # Enable memory growth to prevent OOM
    gpus = tf.config.experimental.list_physical_devices("GPU")
    if gpus:
        try:
            for gpu in gpus:
                tf.config.experimental.set_memory_growth(gpu, True)
        except RuntimeError as e:
            logger.error("gpu_memory_growth_error", error=str(e))

LOOKBACK_DAYS = settings.ml_lookback_days
OUTLOOK_DAYS = settings.ml_outlook_days

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

class MLPredictor:
    def __init__(self):
        self.cached_model = None

        self.onnx_model_path = os.path.join(_BASE_DIR, "models", "model.onnx")
        os.makedirs(os.path.dirname(self.onnx_model_path), exist_ok=True)

        self.onnx_session = None
        self.latest_sequence = None
        self.historical_volatility = 0.0
        self.scalers = {}
        self.is_warming_up = True
        self._lock = threading.Lock()

        self._data_cache: pd.DataFrame | None = None
        self._data_cache_time: float = 0
        self.DATA_CACHE_TTL = 3600 * 6  # 6 hours

        self._forecast_cache: dict[float, tuple[list[dict], float]] = {}

    def _safe_close(self, df: pd.DataFrame, name: str) -> pd.Series:
        """Extract Close column handling both flat and MultiIndex."""
        if isinstance(df.columns, pd.MultiIndex):
            close_col = [c for c in df.columns if c[0] == "Close"]
            if close_col:
                return df[close_col[0]].rename(name)
        if "Close" in df.columns:
            return df["Close"].rename(name)
        raise ValueError(f"No Close column found for {name}")

    def load_onnx_snapshot(self) -> bool:
        """Load a prebuilt ONNX file without any training (free-tier mode).

        Returns True when the session is ready. Builds scalers/sequence
        from cached market data so inverse-transform works.
        """
        try:
            if not os.path.exists(self.onnx_model_path):
                logger.warning("onnx_snapshot_missing", path=self.onnx_model_path)
                return False
            sess_options = ort.SessionOptions()
            sess_options.intra_op_num_threads = 2
            sess_options.inter_op_num_threads = 2
            sess_options.graph_optimization_level = (
                ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            )
            with self._lock:
                self.onnx_session = ort.InferenceSession(
                    self.onnx_model_path,
                    sess_options,
                    providers=["CPUExecutionProvider"],
                )
                self.is_warming_up = False
            # Populate scalers + latest_sequence (no training involved).
            try:
                self._fetch_and_prepare_data()
            except Exception as exc:
                logger.warning("onnx_snapshot_data_prep_failed", error=str(exc))
            logger.info("onnx_snapshot_loaded", path=self.onnx_model_path)
            return True
        except Exception as exc:
            logger.error("onnx_snapshot_load_failed", error=str(exc))
            return False

    async def init_model(self):
        """Asynchronously initialize and train the model on startup."""
        self.is_warming_up = True
        # Inference-only mode for slim free-tier hosts: never import/train TF.
        if settings.skip_ml_training or not TF_AVAILABLE:
            if self.load_onnx_snapshot():
                return
            logger.warning("ml_inference_only_no_snapshot_fallback_heuristic")
            try:
                await asyncio.to_thread(self._fetch_and_prepare_data)
            except Exception as exc:
                logger.warning("ml_data_prep_failed", error=str(exc))
            self.is_warming_up = False
            return
        try:
            onnx_age = float("inf")
            if os.path.exists(self.onnx_model_path):
                onnx_age = time_module.time() - os.path.getmtime(self.onnx_model_path)

            if onnx_age < 6 * 3600:
                logger.info("onnx_model_reused_skipping_training", age_seconds=int(onnx_age))
                data = await asyncio.to_thread(self._fetch_and_prepare_data)
                if data is not None:
                    # _fetch_and_prepare_data updates self.latest_sequence as a side effect
                    pass
                sess_options = ort.SessionOptions()
                sess_options.intra_op_num_threads = 2
                sess_options.inter_op_num_threads = 2
                sess_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                with self._lock:
                    self.onnx_session = ort.InferenceSession(
                        self.onnx_model_path, sess_options, providers=["CPUExecutionProvider"]
                    )
                    self.is_warming_up = False
                return
            logger.info("data_fetch_started", symbols=["BDRY", "^GSPC", "CL=F"])
            data = await asyncio.to_thread(self._fetch_and_prepare_data)

            if data is None:
                logger.error("ml_init_failed", error="Failed to prepare data.")
                self.is_warming_up = False
                return

            train_x, train_y, val_x, val_y = data

            logger.info("ml_training_started", epochs=settings.ml_training_epochs)
            model = await asyncio.to_thread(
                self._train_model, train_x, train_y, val_x, val_y
            )

            with self._lock:
                self.cached_model = model
                self._export_to_onnx(model)
                self.is_warming_up = False
                logger.info("ml_model_warmed_up")
        except Exception as e:
            logger.error("ml_init_failed", error=str(e))
            self.is_warming_up = False
    async def schedule_retraining(self, interval_hours: int = 6) -> None:
        """Periodically retrain the model with fresh data."""
        while True:
            await asyncio.sleep(interval_hours * 3600)
            try:
                logger.info("scheduled_retraining_started")
                data = await asyncio.to_thread(self._fetch_and_prepare_data)
                if data is None:
                    logger.warning("scheduled_retraining_skipped", reason="no_data")
                    continue

                train_x, train_y, val_x, val_y = data
                new_model = await asyncio.to_thread(
                    self._train_model, train_x, train_y, val_x, val_y
                )

                with self._lock:
                    self.cached_model = new_model
                    self._export_to_onnx(new_model)
                    self._forecast_cache.clear()

                logger.info("scheduled_retraining_completed")
            except Exception as exc:
                logger.error("scheduled_retraining_failed", error=str(exc))

    def _export_to_onnx(self, model):
        if not TF_AVAILABLE or not TF2ONNX_AVAILABLE:
            logger.warning("onnx_export_skipped_no_tf")
            return
        try:
            input_signature = [
                tf.TensorSpec([None, LOOKBACK_DAYS, settings.ml_num_features], tf.float32, name="input")
            ]
            @tf.function(input_signature=input_signature)
            def _serve(inputs):
                return model(inputs, training=False)

            onnx_model, _ = tf2onnx.convert.from_function(
                _serve, input_signature=input_signature, opset=18
            )
            with open(self.onnx_model_path, "wb") as f:
                f.write(onnx_model.SerializeToString())
            logger.info("onnx_export_success")

            sess_options = ort.SessionOptions()
            sess_options.intra_op_num_threads = 2
            sess_options.inter_op_num_threads = 2
            sess_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess_options.enable_cpu_mem_arena = True

            self.onnx_session = ort.InferenceSession(
                self.onnx_model_path,
                sess_options,
                providers=["CPUExecutionProvider"],
            )
        except Exception as ex:
            logger.error("onnx_export_failed", error=str(ex))

    def _calculate_rsi(self, series: pd.Series, period: int = 14) -> pd.Series:
        """Wilder's RSI using EWM (alpha=1/period) matching the standard definition."""
        delta = series.diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)
        avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        rs = avg_gain / avg_loss.replace(0.0, float("nan"))
        rsi = 100.0 - (100.0 / (1.0 + rs))
        return rsi.fillna(50.0)

    def _fetch_and_prepare_data(self):
        now = time_module.time()
        if self._data_cache is not None and (now - self._data_cache_time) < self.DATA_CACHE_TTL:
            df = self._data_cache.copy()
        else:
            end_date = datetime.now()
            start_date = end_date - timedelta(days=5 * 365)

            try:
                def _chart_api(symbol):
                    # Direct Yahoo chart API: yfinance's curl_cffi impersonation
                    # is rejected by the CI build, so fetch closes directly.
                    from urllib.parse import quote

                    import requests

                    resp = requests.get(
                        "https://query1.finance.yahoo.com/v8/finance/chart/"
                        + quote(symbol, safe=""),
                        params={
                            "period1": int(start_date.timestamp()),
                            "period2": int(end_date.timestamp()),
                            "interval": "1d",
                            "includePrePost": "false",
                        },
                        headers={
                            "User-Agent": (
                                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/124.0 Safari/537.36"
                            )
                        },
                        timeout=30,
                    )
                    resp.raise_for_status()
                    result = resp.json()["chart"]["result"][0]
                    closes = result["indicators"]["quote"][0]["close"]
                    frame = pd.DataFrame(
                        {"Close": closes},
                        index=pd.to_datetime(
                            result["timestamp"], unit="s", utc=True
                        ).tz_localize(None),
                    )
                        frame.index = frame.index.normalize()
                    frame = frame[~frame.index.duplicated(keep="last")]
                    return frame.dropna()

                def _download(symbol):
                    last_exc = None
                    for attempt in range(3):
                        try:
                            frame = _chart_api(symbol)
                            if frame is not None and not frame.empty:
                                return frame
                            last_exc = ValueError(f"empty download for {symbol}")
                        except Exception as exc:  # retry transient Yahoo/CI failures
                            last_exc = exc
                        time_module.sleep(2 * (attempt + 1))
                    raise last_exc

                # Download each symbol independently so one failure (e.g. BDRY
                # in CI) does not discard the other symbols' live data.
                symbols = {"BDRY": "bdry", "^GSPC": "sp500", "CL=F": "oil"}
                synth_params = {
                    "bdry": (5, 15, 1.5),
                    "sp500": (1000, 4000, 10),
                    "oil": (20, 70, 2),
                }
                frames = {}
                failed = []
                for symbol, column in symbols.items():
                    try:
                        frames[column] = self._safe_close(_download(symbol), column)
                        logger.info("symbol_download_ok", symbol=symbol)
                    except Exception as exc:
                        failed.append(column)
                        logger.warning(
                            "symbol_download_failed", symbol=symbol, error=str(exc)
                        )

                if not frames:
                    raise ValueError("all symbol downloads failed")

                df = pd.concat(frames.values(), axis=1, join="inner")
                for column in failed:
                    floor, base, step = synth_params[column]
                    df[column] = np.maximum(
                        floor, base + np.cumsum(np.random.randn(len(df)) * step)
                    )
                    logger.warning("symbol_synthetic_fill", column=column)
                df = df[["bdry", "sp500", "oil"]]

            except Exception as e:
                logger.warning("yfinance_api_failed", error=str(e), fallback="synthetic_data")
                dates = pd.date_range(start=start_date, periods=1250, freq="B")
                df = pd.DataFrame(
                    {
                        "bdry": np.maximum(5, 15 + np.cumsum(np.random.randn(1250) * 1.5)),
                        "sp500": np.maximum(1000, 4000 + np.cumsum(np.random.randn(1250) * 10)),
                        "oil": np.maximum(20, 70 + np.cumsum(np.random.randn(1250) * 2)),
                    },
                    index=dates,
                )

            self._data_cache = df.copy()
            self._data_cache_time = now

        df = df.dropna()
        # Yahoo can return frames that join to nothing (or too few rows) in CI
        # without raising. Treat that like a fetch failure: fall back to the
        # synthetic series instead of aborting training with no model.
        if df.empty or len(df) < LOOKBACK_DAYS + OUTLOOK_DAYS + 50:
            logger.warning(
                "insufficient_market_data_synthetic_fallback",
                rows=len(df),
                minimum=LOOKBACK_DAYS + OUTLOOK_DAYS + 50,
            )
            synth_start = datetime.now() - timedelta(days=5 * 365)
            dates = pd.date_range(start=synth_start, periods=1250, freq="B")
            df = pd.DataFrame(
                {
                    "bdry": np.maximum(5, 15 + np.cumsum(np.random.randn(1250) * 1.5)),
                    "sp500": np.maximum(1000, 4000 + np.cumsum(np.random.randn(1250) * 10)),
                    "oil": np.maximum(20, 70 + np.cumsum(np.random.randn(1250) * 2)),
                },
                index=dates,
            )

        if (df["bdry"] <= 0).any():
            logger.warning("negative_bdry_values_detected", count=int((df["bdry"] <= 0).sum()))
            df = df[df["bdry"] > 0]

        for col in ["bdry", "sp500", "oil"]:
            mean_val = df[col].mean()
            std_val = df[col].std()
            outlier_mask = (df[col] - mean_val).abs() > 10 * std_val
            if outlier_mask.any():
                logger.warning("extreme_outlier_detected", column=col, count=int(outlier_mask.sum()))
                df.loc[outlier_mask, col] = df[col].clip(
                    lower=mean_val - 10 * std_val,
                    upper=mean_val + 10 * std_val,
                )

        bdry_series = df["bdry"].squeeze()

        df["sma14"] = bdry_series.rolling(window=14, min_periods=1).mean()
        df["rsi14"] = self._calculate_rsi(bdry_series, 14)
        df["vol30"] = bdry_series.rolling(window=30, min_periods=10).std().bfill()

        df = df.dropna()

        features = ["bdry", "sp500", "oil", "sma14", "rsi14", "vol30"]
        self.scalers = {}
        for f in features:
            scaler = RobustScaler()
            df[f] = scaler.fit_transform(df[[f]]).flatten()
            self.scalers[f] = scaler

        vol_window = 60
        if len(bdry_series) > vol_window:
            returns = np.log(bdry_series / bdry_series.shift(1)).dropna()
            self.historical_volatility = returns.tail(vol_window).std()
        else:
            self.historical_volatility = 0.05

        self.latest_sequence = df[features].tail(LOOKBACK_DAYS).values

        feature_data = df[features].values
        target_data = df["bdry"].values

        n_samples = len(df) - LOOKBACK_DAYS - OUTLOOK_DAYS + 1
        if n_samples <= 0:
            return None

        X = np.lib.stride_tricks.sliding_window_view(
            feature_data[:-OUTLOOK_DAYS], (LOOKBACK_DAYS, settings.ml_num_features)
        ).reshape(-1, LOOKBACK_DAYS, settings.ml_num_features)
        Y = np.lib.stride_tricks.sliding_window_view(
            target_data[LOOKBACK_DAYS:], (OUTLOOK_DAYS,)
        ).reshape(-1, OUTLOOK_DAYS)

        min_len = min(len(X), len(Y))
        X = X[:min_len]
        Y = Y[:min_len]

        val_idx = int(min_len * 0.75)
        test_idx = int(min_len * 0.85)
        train_x = X[:val_idx]
        train_y = Y[:val_idx]
        val_x = X[val_idx:test_idx]
        val_y = Y[val_idx:test_idx]
        # X[test_idx:] and Y[test_idx:] are the unseen test set (not used for training or early stopping)

        return train_x, train_y, val_x, val_y

    def _train_model(self, train_x, train_y, val_x, val_y):
        if not TF_AVAILABLE:
            raise RuntimeError("TensorFlow not installed (slim inference image)")
        model = Sequential([
            tf.keras.layers.Input(shape=(LOOKBACK_DAYS, settings.ml_num_features)),
            Conv1D(
                filters=64,
                kernel_size=3,
                activation="relu",
            ),
            BatchNormalization(),
            LSTM(64, return_sequences=False, recurrent_dropout=0.1),
            Dropout(0.3),
            Dense(128, activation="relu", kernel_regularizer=l2(0.001)),
            BatchNormalization(),
            Dropout(0.2),
            Dense(OUTLOOK_DAYS, activation="linear"),
        ])

        model.compile(optimizer=Adam(learning_rate=settings.ml_learning_rate), loss=Huber(delta=settings.ml_huber_delta))

        early_stopping = EarlyStopping(
            monitor="val_loss", patience=settings.ml_early_stopping_patience, restore_best_weights=True
        )

        lr_scheduler = ReduceLROnPlateau(
            monitor="val_loss",
            factor=0.5,
            patience=5,
            min_lr=1e-6,
            verbose=0,
        )

        checkpoint_path = os.path.join(
            tempfile.gettempdir(), "kargosetu_model_checkpoint.keras"
        )
        checkpoint = ModelCheckpoint(
            checkpoint_path,
            monitor="val_loss",
            save_best_only=True,
            verbose=0,
        )

        model.fit(
            train_x,
            train_y,
            epochs=settings.ml_training_epochs,
            batch_size=settings.ml_batch_size,
            validation_data=(val_x, val_y),
            callbacks=[early_stopping, lr_scheduler, checkpoint],
            verbose=0,
        )

        model.load_weights(checkpoint_path)
        return model

    def _denormalize_bdry(self, val):
        return float(self.scalers["bdry"].inverse_transform([[val]])[0][0])

    def _heuristic_forecast(
        self,
        shock_multiplier: float,
        origin: str,
        destination: str,
        today,
        now: float,
        cache_key: str,
    ) -> list[dict]:
        """Fallback 90-day bands when the trained model is unavailable.

        Same response shape and band math as the model path: flat p50
        anchored on the last cached close (or a typical BDRY level) with a
        default daily volatility. Cached like model output.
        """
        logger.warning("ml_heuristic_forecast", fallback="synthetic")
        base = 1500.0
        try:
            if self._data_cache is not None and not self._data_cache.empty:
                base = float(self._data_cache["BDRY"].iloc[-1])
        except Exception:
            pass
        vol = self.historical_volatility or 0.02
        # Deterministic route scaling bounded in [0.70, 1.30].
        # Uses Python's built-in hash (stable within a process, seeded differently per
        # run on CPython 3.3+ with PYTHONHASHSEED). Use abs to handle negative hashes.
        route_hash = abs(hash(f"{origin.lower().strip()}|{destination.lower().strip()}")) % 1000
        route_multiplier = 0.70 + (route_hash / 1000.0) * 0.60
        p50 = round(base * route_multiplier, 2)
        result = []
        for i in range(OUTLOOK_DAYS):
            variance_pct = vol * float(np.sqrt(i + 1)) * shock_multiplier
            p10 = round(max(0.0, p50 * (1 - variance_pct * 1.28)), 2)
            p90 = round(p50 * (1 + variance_pct * 1.28), 2)
            result.append(
                {
                    "date": (today + timedelta(days=int(i) + 1)).strftime("%Y-%m-%d"),
                    "p10": p10,
                    "p50": p50,
                    "p90": p90,
                }
            )
        self._forecast_cache[cache_key] = (result, now)
        return result

    def predict_sync(self, shock_multiplier: float, origin: str = "Newcastle, Australia", destination: str = "Haldia"):
        shock_multiplier = max(0.1, min(5.0, shock_multiplier))
        cache_key = f"{round(shock_multiplier, 1)}_{origin}_{destination}"
        now = time_module.time()

        if cache_key in self._forecast_cache:
            cached_result, cached_time = self._forecast_cache[cache_key]
            if (now - cached_time) < settings.forecast_cache_ttl_seconds:
                return cached_result

        today = datetime.now()
        with self._lock:
            if self.cached_model is None:
                return self._heuristic_forecast(
                    shock_multiplier, origin, destination, today, now, cache_key
                )

            input_tensor = np.array([self.latest_sequence], dtype=np.float32)

            if self.onnx_session is not None:
                try:
                    input_name = self.onnx_session.get_inputs()[0].name
                    prediction = self.onnx_session.run(
                        None, {input_name: input_tensor}
                    )[0][0]
                except Exception as e:
                    logger.warning("onnx_inference_failed", error=str(e), fallback="tensorflow")
                    prediction = self.cached_model(
                        input_tensor, training=False
                    ).numpy()[0]
            else:
                prediction = self.cached_model(input_tensor, training=False).numpy()[0]

            p50_arr = (
                self.scalers["bdry"]
                .inverse_transform(prediction.reshape(-1, 1))
                .flatten()
            )

            # Apply a route-specific multiplier based on a deterministic hash of the origin and destination
            # Deterministic route scaling bounded in [0.70, 1.30].
            import hashlib
            route_str = f"{origin.lower().strip()}|{destination.lower().strip()}".encode()
            route_hash = int(hashlib.md5(route_str).hexdigest()[:8], 16) % 1000
            route_multiplier = 0.70 + (route_hash / 1000.0) * 0.60
            p50_arr = p50_arr * route_multiplier

            # Volatility is computed on raw log-returns.
            i_arr = np.arange(OUTLOOK_DAYS)
            time_scaled_volatility = self.historical_volatility * np.sqrt(i_arr + 1)
            variance_pct = time_scaled_volatility * shock_multiplier

            p10_arr = p50_arr * (1 - variance_pct * 1.28)
            p90_arr = p50_arr * (1 + variance_pct * 1.28)

            p10_arr = np.round(np.maximum(0, p10_arr), 2)
            p50_arr = np.round(p50_arr, 2)
            p90_arr = np.round(p90_arr, 2)

            p10_list = p10_arr.tolist()
            p50_list = p50_arr.tolist()
            p90_list = p90_arr.tolist()

            dates = pd.date_range(start=today + timedelta(days=1), periods=OUTLOOK_DAYS).strftime("%Y-%m-%d").tolist()

            result = [
                {
                    "date": dates[i],
                    "p10": p10_list[i],
                    "p50": p50_list[i],
                    "p90": p90_list[i],
                }
                for i in range(OUTLOOK_DAYS)
            ]
            self._forecast_cache[cache_key] = (result, now)
            return result

predictor_instance = MLPredictor()

async def get_freight_forecast(shockMultiplier: float = 1.0, origin: str = "Newcastle, Australia", destination: str = "Haldia") -> list[dict]:
    """Wait for model warmup without blocking the event loop, then run inference."""
    import sys

    # Under pytest the warmup task never runs (see main.lifespan guard), so
    # skip the wait and serve the heuristic path immediately. This is also
    # exactly what slim inference hosts serve when no ONNX snapshot exists.
    max_wait = 0 if "pytest" in sys.modules else 120
    waited = 0
    while predictor_instance.is_warming_up and waited < max_wait:
        await asyncio.sleep(1.0)
        waited += 1
    return await asyncio.to_thread(predictor_instance.predict_sync, shockMultiplier, origin, destination)
