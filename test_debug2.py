from candidate_pipeline import CandidatePipeline, OptionsCandidate

# Create a candidate like the test does
ce_rows = [
    {'timestamp': '2026-01-01T09:30:00+05:30', 'strike': 23500.0, 'expiry': '2026-01-29', 'option_type': 'CE', 'open': 10.2, 'high': 11.2, 'low': 10.0, 'close': 10.2, 'volume': 5000, 'open_interest': 2500, 'bid': 10.0, 'ask': 10.2, 'exchange': 'NSE', 'underlying_symbol': 'NIFTY', 'lot_size': 65}
]
candidate = OptionsCandidate(
    candidate_id='TEST', signal_timestamp='2026-01-01T09:30:00+05:30',
    underlying_symbol='NIFTY', strategy_name='test', direction='bullish',
    option_type='CE', entry_price=23500.0, stop_loss=23450.0, target=23550.0,
    signal_reason='test', underlying_price_at_signal=23500.0,
    exchange='NSE', option_candles=ce_rows, underlying_candles=[],
)
pipeline = CandidatePipeline(
    csv_candles_path='', initial_equity=500000.0, risk_per_trade_pct=0.30,
    max_daily_loss_pct=1.0, max_trades_per_day=5, max_consecutive_losses=2,
    time_cutoff_ist='14:30', max_open_positions=5,
)
pipeline.add_candidate(candidate)
selected = pipeline.select_contracts_for_candidates()
print('selected[0].contract_eligibility:', selected[0].contract_eligibility)
print('selected[0].selected_contract:', selected[0].selected_contract)
if selected[0].selected_contract:
    print('selected_contract type:', type(selected[0].selected_contract))
    print('selected_contract keys:', list(selected[0].selected_contract.keys()))
    if 'ce_contract' in selected[0].selected_contract:
        print('ce_contract option_type:', selected[0].selected_contract['ce_contract'].get('option_type'))
    if 'pe_contract' in selected[0].selected_contract:
        print('pe_contract option_type:', selected[0].selected_contract['pe_contract'].get('option_type'))