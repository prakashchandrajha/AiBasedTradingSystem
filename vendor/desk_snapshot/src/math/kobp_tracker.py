import math

class KineticOrderBookPressure:
    """
    Kinetic Order Book Pressure (KOBP) mathematically maps spatial L2 imbalance.
    It weights the aggregate volume at each price level by the inverse square of its
    distance to the mid-price (1/d^2).
    This strictly punishes 'spoofing' orders placed deep in the book, while heavily
    rewarding genuine, aggressive limit orders placed at the inside quote.
    """
    def __init__(self, ema_alpha: float = 0.2, tick_size: float = 0.05):
        self.ema_alpha = ema_alpha
        self.tick_size = tick_size
        self.min_distance = tick_size * 1.0
        self.ema_net_kobp = 0.0
        self.is_initialized = False

    def update(self, depth_buy: list, depth_sell: list, ltp: float = 0.0) -> dict:
        """
        depth_buy: list of dicts [{'price': x, 'quantity': y, 'orders': z}, ...]
        depth_sell: list of dicts [{'price': x, 'quantity': y, 'orders': z}, ...]
        Returns dict with net_kobp [-1, 1], and momentum
        """
        if not depth_buy or not depth_sell:
            return {"net_kobp": 0.0, "ema_kobp": 0.0, "momentum": 0.0, "kobp_bid": 0.0, "kobp_ask": 0.0}

        best_bid = float(depth_buy[0].get('price', 0))
        best_ask = float(depth_sell[0].get('price', 0))

        if best_bid == 0 or best_ask == 0:
            return {"net_kobp": 0.0, "ema_kobp": 0.0, "momentum": 0.0, "kobp_bid": 0.0, "kobp_ask": 0.0}

        mid_price = (best_bid + best_ask) / 2.0
        
        # Spread-normalized distance from each side's own touch (scale-free across
        # NIFTY/BANKNIFTY futures & options, invariant to spread widening).
        spread_unit = max(best_ask - best_bid, self.tick_size)

        kobp_bid = 0.0
        for lvl in depth_buy:
            px = float(lvl.get('price', 0))
            qty = float(lvl.get('quantity', 0))
            if px == 0 or qty == 0:
                continue

            d_norm = 1.0 + max(0.0, best_bid - px) / spread_unit
            weight = 1.0 / (d_norm * d_norm)
            kobp_bid += qty * weight

        kobp_ask = 0.0
        for lvl in depth_sell:
            px = float(lvl.get('price', 0))
            qty = float(lvl.get('quantity', 0))
            if px == 0 or qty == 0:
                continue

            d_norm = 1.0 + max(0.0, px - best_ask) / spread_unit
            weight = 1.0 / (d_norm * d_norm)
            kobp_ask += qty * weight

        total_pressure = kobp_bid + kobp_ask
        if total_pressure == 0:
            net_kobp = 0.0
        else:
            net_kobp = (kobp_bid - kobp_ask) / total_pressure
            
        if not self.is_initialized:
            self.ema_net_kobp = net_kobp
            self.is_initialized = True
        else:
            self.ema_net_kobp = (self.ema_alpha * net_kobp) + ((1.0 - self.ema_alpha) * self.ema_net_kobp)
            
        momentum = net_kobp - self.ema_net_kobp

        return {
            "net_kobp": net_kobp,
            "ema_kobp": self.ema_net_kobp,
            "momentum": momentum,
            "kobp_bid": kobp_bid,
            "kobp_ask": kobp_ask
        }
