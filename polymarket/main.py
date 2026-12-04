import asyncio

from collectors.polymarket_ws import collect_orderbook


if __name__ == "__main__":
    try:
        asyncio.run(collect_orderbook())

    except KeyboardInterrupt:
        print("\nCollector stopped.")