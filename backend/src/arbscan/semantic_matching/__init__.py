"""Framework-independent semantic matching public API."""
from .integration import semantic_match, parse_with, as_market
from .logic import verify_pair, verify_group, Market
from .adapter import normalize, load_markets, to_market
from .discovery import candidates
from .evaluation import metrics
