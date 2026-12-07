import time
import numpy as np

class TimeBucketBuffer:
    """
    A time-based ring buffer that aggregates volume into 1-second buckets.
    Maintains a rolling window (default 60 seconds) of volume.
    Evicts by TIME, not by TICK COUNT, preventing velocity distortion.
    """
    def __init__(self, window_seconds: int = 60):
        self.window_seconds = window_seconds
        # Ring buffer of size `window_seconds`
        self.buckets = np.zeros(window_seconds, dtype=np.int64)
        # Array of bucket timestamps (seconds since epoch)
        self.timestamps = np.zeros(window_seconds, dtype=np.int64)
        
    def add_volume(self, timestamp_ns: int, volume: int):
        """
        Add traded quantity (volume) at the given timestamp.
        timestamp_ns is the exchange timestamp in nanoseconds.
        CRITICAL: Use last_traded_quantity, not cumulative day volume.
        """
        if volume <= 0:
            return
            
        sec = int(timestamp_ns // 1_000_000_000)
        idx = sec % self.window_seconds
        
        # If the timestamp at this index is stale (we've looped around), reset it
        if self.timestamps[idx] != sec:
            self.buckets[idx] = volume
            self.timestamps[idx] = sec
        else:
            # Same second, aggregate volume
            self.buckets[idx] += volume

    def get_rolling_volume(self, current_time_ns: int = None) -> int:
        """
        Returns the total volume in the last `window_seconds`.
        Extremely fast vectorized sum over max 60 elements.
        """
        if current_time_ns is None:
            current_time_ns = time.time_ns()
            
        current_sec = int(current_time_ns // 1_000_000_000)
        cutoff_sec = current_sec - self.window_seconds
        
        # Create a boolean mask of valid timestamps (newer than cutoff)
        valid_mask = self.timestamps > cutoff_sec
        
        # Return sum of buckets where timestamp is valid
        return int(np.sum(self.buckets[valid_mask]))
        
    def clear(self):
        """Reset the buffer."""
        self.buckets.fill(0)
        self.timestamps.fill(0)
