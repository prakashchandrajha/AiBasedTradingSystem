import math
from typing import Tuple, Optional

def get_asymmetric_thresholds(
    gap_pct: Optional[float], 
    tick_time_sec: float, 
    market_open_sec: float, 
    base_long_threshold: float, 
    base_short_threshold: float,
    current_price: float,
    prev_close: float
) -> Tuple[float, float]:
    """
    Computes dynamically fading entry thresholds for OFI based on pre-market gap momentum.
    
    Returns (long_entry_threshold, short_entry_threshold).
    NOTE: Exits should NOT use these thresholds; they should use symmetric base thresholds.
    """
    # 1. Bad Data Fallback: NaN or None returns symmetric thresholds
    if gap_pct is None or not math.isfinite(gap_pct):
        return base_long_threshold, base_short_threshold

    # 2. Clock: Seconds since market open (09:15 IST)
    elapsed_sec = tick_time_sec - market_open_sec
    
    # After 15 minutes (900 seconds) or before market open, use symmetric thresholds
    if elapsed_sec < 0 or elapsed_sec >= 900:
        return base_long_threshold, base_short_threshold
        
    # 3. Gap Retrace Invalidation
    # A half-filled gap isn't a "profit-taking dip", it's a trend invalidation.
    if gap_pct > 0:
        gap_size = prev_close * (gap_pct / 100.0)
        retrace = (prev_close + gap_size) - current_price
        if retrace >= (gap_size * 0.5):
            return base_long_threshold, base_short_threshold
    elif gap_pct < 0:
        gap_size = prev_close * (abs(gap_pct) / 100.0)
        retrace = current_price - (prev_close - gap_size)
        if retrace >= (gap_size * 0.5):
            return base_long_threshold, base_short_threshold

    # 4. Bias Shape: Fade linearly to exactly 1.0x at 09:30
    fade_factor = 1.0 - (elapsed_sec / 900.0)
    
    # 5. Blocking and Scaling
    long_thresh = base_long_threshold
    short_thresh = base_short_threshold
    
    if gap_pct > 1.5:
        # Bullish Gap - Relax longs, penalize/block shorts
        long_thresh = base_long_threshold * (1.0 - (0.15 * fade_factor)) # Down to 0.85x
        if gap_pct >= 3.0:
            short_thresh = float('inf') # Hard block counter-trend
        else:
            short_thresh = base_short_threshold * (1.0 + (2.0 * fade_factor)) # Up to 3.0x
            
    elif gap_pct < -1.5:
        # Bearish Gap - Relax shorts, penalize/block longs
        short_thresh = base_short_threshold * (1.0 - (0.15 * fade_factor)) # Down to 0.85x
        if gap_pct <= -3.0:
            long_thresh = float('inf') # Hard block counter-trend
        else:
            long_thresh = base_long_threshold * (1.0 + (2.0 * fade_factor)) # Up to 3.0x
            
    return long_thresh, short_thresh

def test_invariants():
    # Helper to check
    base_l = 2.0
    base_s = 2.0
    prev_close = 100.0
    market_open = 0.0
    
    print("Testing Invariants...")
    
    # 1. Freeze after 09:30
    l, s = get_asymmetric_thresholds(4.0, 901, market_open, base_l, base_s, 104.0, prev_close)
    assert l == 2.0 and s == 2.0, "Must reset to base after 900 seconds"
    
    # 2. NaN / None Gap
    l, s = get_asymmetric_thresholds(float('nan'), 10, market_open, base_l, base_s, 100, prev_close)
    assert l == 2.0 and s == 2.0, "Must handle NaN safely"
    
    # 3. Hard Block
    l, s = get_asymmetric_thresholds(4.0, 10, market_open, base_l, base_s, 104.0, prev_close)
    assert l < 2.0 and math.isinf(s), "Must apply hard block (inf) for extreme gaps"
    
    # 4. Gap Retrace Invalidation
    l, s = get_asymmetric_thresholds(4.0, 10, market_open, base_l, base_s, 101.9, prev_close) # Dropped past 50%
    assert l == 2.0 and s == 2.0, "Must invalidate if gap retraces 50%"
    
    print("✅ All invariants passed.")

if __name__ == "__main__":
    test_invariants()
