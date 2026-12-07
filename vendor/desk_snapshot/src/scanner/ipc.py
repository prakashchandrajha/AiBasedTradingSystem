import os
import zmq
import json
import time

SCANNER_ZMQ_URL = os.environ.get("SCANNER_ZMQ_URL", "tcp://127.0.0.1:9899")

import math

def _sanitize_for_json(obj):
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    elif isinstance(obj, dict):
        sanitized = {}
        for key, value in obj.items():
            clean_value = _sanitize_for_json(value)
            if clean_value is not None or value is None:
                sanitized[key] = clean_value
        return sanitized
    elif isinstance(obj, (list, tuple)):
        return [_sanitize_for_json(v) for v in obj]
    return obj

class ScannerAlertSender:
    """Sends breakout alerts via ZeroMQ PUB socket to the main reactor."""
    def __init__(self):
        self.context = zmq.Context()
        self._seq = 0
        self.send_failures = 0
        # XPUB preserves PUB's send wire protocol while exposing the subscriber's
        # subscription command.  That gives deterministic replay/tests a real
        # readiness signal instead of guessing with a sleep.
        self.sock = self.context.socket(zmq.XPUB)
        self.sock.setsockopt(zmq.XPUB_VERBOSE, 1)
        # The scanner (publisher) binds to the socket, reactor (subscriber) connects
        try:
            self.sock.bind(SCANNER_ZMQ_URL)
        except zmq.error.ZMQError as e:
            self.context.term()
            raise RuntimeError(f"ZMQ Bind Error: {e}") from e
        
    def send_alert(self, symbol: str, reason: str, ltp: float, direction: str, atr: float = None, **kwargs):
        payload = {
            "symbol": symbol,
            "direction": direction,
            "reason": reason,
            "ltp": ltp,
            "source": "smart_trading.scanner"
        }
        if atr is not None:
            payload["atr"] = atr
        # Pass through any extra fields (delta, gamma, sizing_lots, etc.)
        self._seq += 1
        payload.update({
            "seq_id": self._seq,
            **{k: v for k, v in kwargs.items() if v is not None}
        })
        sanitized = _sanitize_for_json(payload)
        try:
            data = json.dumps(sanitized, allow_nan=False)
        except (TypeError, ValueError) as error:
            self.send_failures += 1
            raise ValueError(f"Invalid alert payload for {symbol}: {error}") from error
        # We use PUB socket, so no topic prefix is needed for our simple single-topic setup
        try:
            self.sock.send_string(data)
        except Exception as e:
            self.send_failures += 1
            raise RuntimeError(f"Failed to send ZMQ alert for {symbol}: {e}") from e
        return True

    def wait_for_subscription(self, timeout: float = 2.0) -> bool:
        """Wait for an actual SUBSCRIBE command from a connected subscriber.

        PUB/SUB silently drops messages sent before subscription propagation.  The
        XPUB control event is the protocol-level acknowledgement that the SUB
        side has completed its subscription handshake; it is not a fixed delay or
        a claim that an alert was already delivered.
        """
        if timeout < 0 or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be a non-negative number")
        deadline = time.monotonic() + float(timeout)
        poller = zmq.Poller()
        poller.register(self.sock, zmq.POLLIN)
        while True:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            events = dict(poller.poll(remaining_ms))
            if self.sock not in events:
                raise TimeoutError("no subscriber handshake received before timeout")
            message = self.sock.recv()
            if message and message[0] == 1:  # subscribe; 0 is unsubscribe
                return True
