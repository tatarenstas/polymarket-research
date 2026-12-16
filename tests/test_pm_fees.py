from pmresearch.pm_fees import BTC_UPDOWN, CRYPTO_V2, FeeSchedule


def test_btc_fee_at_half():
    assert abs(BTC_UPDOWN.taker_fee(0.5) - 0.0125) < 1e-12
    assert abs(BTC_UPDOWN.maker_rebate(0.5) - 0.0025) < 1e-12
    assert abs(CRYPTO_V2.taker_fee(0.5) - 0.0025) < 1e-12


def test_from_gamma():
    m = {"feesEnabled": True, "feeSchedule": {"exponent": 1, "rate": 0.05, "takerOnly": True, "rebateRate": 0.2}}
    assert FeeSchedule.from_gamma(m) == BTC_UPDOWN
    assert FeeSchedule.from_gamma({}).taker_fee(0.5) == 0.0
    assert FeeSchedule.from_gamma({**m, "feesEnabled": False}).taker_fee(0.5) == 0.0


def test_edges():
    assert BTC_UPDOWN.taker_fee(0.0) == 0.0 and BTC_UPDOWN.taker_fee(1.0) == 0.0
    assert abs(BTC_UPDOWN.taker_fee_frac(0.5) - 0.025) < 1e-12
