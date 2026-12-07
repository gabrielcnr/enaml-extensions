import logging
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import pandas as pd


logger = logging.getLogger(__name__)


def _monitor_df_changes(df_proxy):
    import pandas as pd

    if df_proxy.instrumentation_enabled:
        logger.info(
            'Starting DataFrameProxy thread for monitoring changes and refreshing ticking cells %s',
            threading.current_thread(),
        )

    from enaml.application import deferred_call

    current_values = df_proxy.values
    interval = df_proxy.tick_interval_ms / 1_000

    while df_proxy.is_active():
        time.sleep(interval)

        t0 = time.perf_counter()

        with df_proxy.lock:
            new_values = df_proxy.df.values.copy()

        if new_values.shape != current_values.shape:
            current_values = new_values
            continue

        row_indexes, col_indexes = np.where(
            ~((current_values == new_values) | (pd.isna(current_values) & pd.isna(new_values)))
        )

        if len(row_indexes):
            deferred_call(df_proxy.update_values_and_refresh_cells, new_values, row_indexes, col_indexes)

        current_values = new_values

        if df_proxy.instrumentation_enabled:
            elapsed = time.perf_counter() - t0
            logger.info('It took %.3f s inside the monitoring thread', elapsed)

    if df_proxy.instrumentation_enabled:
        logger.info('Thread died: DataFrameProxy ticking monitor %s', threading.current_thread())


class DataFrameProxy:
    def __init__(
        self,
        df: 'pd.DataFrame',
        *,
        tick_interval_ms: int = 0,
        refresh_cells_callback: Callable[[list, list], None] | None = None,
        instrumentation_enabled: bool = False,
    ):
        if tick_interval_ms > 0 and refresh_cells_callback is None:
            raise ValueError(
                'You must pass a callback to handle refreshing cells when you pass a tick_interval_ms > 0.'
            )
        if tick_interval_ms <= 0 and refresh_cells_callback is not None:
            raise ValueError(
                'You should specify a tick_interval_ms refresh interval in milliseconds when you '
                'pass a refresh_cells_callback.'
            )
        # callers mutating df in place must hold this so the monitor never snapshots a half-applied change
        self.lock = threading.RLock()
        self.values = df.values
        self.df = df
        self.df_index = df.index
        self.tick_interval_ms = tick_interval_ms
        self.refresh_cells_callback = refresh_cells_callback
        self.instrumentation_enabled = instrumentation_enabled
        self._is_active = True
        if self.is_ticking:
            t = threading.Thread(target=_monitor_df_changes, args=(self,), daemon=True)
            t.start()

    def update_values_and_refresh_cells(self, new_values, row_indexes, col_indexes):
        # must be called in the main thread!
        if self.refresh_cells_callback is None:
            return  # deactivated while this update waited for the main thread
        t0 = time.perf_counter()
        self.values = new_values
        self.refresh_cells_callback(row_indexes, col_indexes)

        if self.instrumentation_enabled:
            elapsed = time.perf_counter() - t0
            changed_col_names = {i: self.df.columns[i] for i in set(col_indexes)}
            logger.info(
                'It took %.3f s inside the main thread refreshing %d cells - modified cols: %s',
                elapsed,
                len(row_indexes),
                changed_col_names,
            )

    @property
    def is_ticking(self):
        return self.tick_interval_ms > 0

    def deactivate(self):
        self._is_active = False
        # Usually a method of the widget that holds this proxy: a cycle enaml < 0.20 can hide from the garbage collector.
        self.refresh_cells_callback = None

    def is_active(self):
        return self._is_active

    def __getitem__(self, item):
        return self.values[item]

    def __len__(self):
        return len(self.values)
