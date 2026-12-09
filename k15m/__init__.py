"""
kalshi15m-alerts -- read-only alert bot for Kalshi 15-minute metals markets.

The package never places orders.  Every Kalshi call is a READ call and the
HTTP client physically refuses to hit order/trade/portfolio endpoints.
"""

__version__ = "1.0.0"
