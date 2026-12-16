from pmresearch.pm_clob import FeedLag, exch_lag_ms


def test_exch_lag_ms():
    assert exch_lag_ms({"timestamp": "1000"}, 1.05) == 50.0
    assert exch_lag_ms({}, 1.0) is None
    assert exch_lag_ms({"event_type": "book", "timestamp": "1"}, 100.0) is None
    assert exch_lag_ms({"timestamp": "x"}, 1.0) is None


def test_feed_lag_stale_and_recovers():
    f = FeedLag(threshold_ms=1000, window_s=5)
    assert not f.stale(0.0)
    for i in range(10):
        f.observe(20, i * 0.1)
    assert not f.stale(1.0)
    for i in range(30):
        f.observe(4000, 2 + i * 0.1)
    assert f.stale(5.0)
    for i in range(60):
        f.observe(20, 10 + i * 0.1)
    assert not f.stale(16.0)
    assert "p50" in f.summary()


def test_feed_lag_quantile_catches_partial_lag():
    # 30% of messages 4 s late: median gate stays quiet, p90 gate fires
    med, p90 = FeedLag(q=0.5), FeedLag(q=0.9)
    for i in range(100):
        lag = 4000 if i % 10 < 3 else 20
        med.observe(lag, i * 0.01)
        p90.observe(lag, i * 0.01)
    assert not med.stale(1.0) and p90.stale(1.0)
