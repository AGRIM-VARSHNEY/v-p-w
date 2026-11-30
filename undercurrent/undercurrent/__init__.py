"""Undercurrent — the money flows under the price, from official sources only.

Every number this package emits is traceable to a single publisher response:
the exact URL requested, when it was retrieved, and the SHA-256 of the bytes
received. Nothing is estimated, interpolated or forward-filled. If a source
cannot be fetched or parsed, its dataset is reported as unavailable instead
of being filled in.
"""

__version__ = "0.1.0"
