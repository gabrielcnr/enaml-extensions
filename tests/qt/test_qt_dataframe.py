import threading
import time

import numpy as np
import pandas as pd

from enamlext.qt.qt_dataframe import DataFrameProxy


def test_monitor_never_snapshots_a_mutation_in_progress_under_the_proxy_lock(enaml_app, qtbot):
    n = 100
    df = pd.DataFrame({'a': np.zeros(n), 'b': np.zeros(n), 'obj': [object() for _ in range(n)]})
    snapshots = []
    proxy = DataFrameProxy(
        df, tick_interval_ms=10, refresh_cells_callback=lambda rows, cols: snapshots.append(proxy.values)
    )

    def update_a_then_b():
        with proxy.lock:
            df.update(pd.DataFrame({'a': np.ones(n)}))
            time.sleep(0.2)  # spans many ticks, so an unsynchronised monitor would snapshot here
            df.update(pd.DataFrame({'b': np.ones(n)}))

    writer = threading.Thread(target=update_a_then_b)
    writer.start()
    try:
        qtbot.waitUntil(lambda: bool(snapshots) and (snapshots[-1][:, 1] == 1).all(), timeout=2000)
    finally:
        writer.join()
        proxy.deactivate()

    for snapshot in snapshots:
        assert (snapshot[:, 0] == snapshot[:, 1]).all()


def test_update_that_arrives_after_deactivate_is_ignored():
    df = pd.DataFrame({'a': [1.0, 2.0]})
    refreshed = []
    proxy = DataFrameProxy(df, tick_interval_ms=10, refresh_cells_callback=lambda rows, cols: refreshed.append(rows))

    proxy.deactivate()
    proxy.update_values_and_refresh_cells(df.values.copy(), [0], [0])

    assert refreshed == []


def test_monitor_keeps_running_and_detecting_changes_after_the_frame_changes_shape(enaml_app, qtbot):
    df = pd.DataFrame({'a': [1.0, 2.0], 'b': [3.0, 4.0]})
    refreshed = []
    threads_before = set(threading.enumerate())
    proxy = DataFrameProxy(df, tick_interval_ms=10, refresh_cells_callback=lambda rows, cols: refreshed.append(cols))
    (monitor,) = set(threading.enumerate()) - threads_before
    try:
        with proxy.lock:
            df['c'] = [5.0, 6.0]
        time.sleep(0.1)  # several ticks with the new shape
        assert monitor.is_alive()

        with proxy.lock:
            df.iat[0, 2] = 7.0
        qtbot.waitUntil(lambda: bool(refreshed), timeout=2000)
    finally:
        proxy.deactivate()

    assert list(refreshed[-1]) == [2]
