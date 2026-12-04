import hashlib


def calculate_book_hash(record):

    serialized = (
        record["bids"]
        + "|"
        + record["asks"]
    )

    return hashlib.sha1(
        serialized.encode("utf-8")
    ).hexdigest()


class BookDeduplicator:

    def __init__(self):

        self.last_hashes = {}

        self.total_records = 0
        self.changed_records = 0
        self.duplicate_records = 0

    def process(self, record):

        self.total_records += 1

        key = (
            record["venue"],
            record["market_id"],
            record["outcome"]
        )

        book_hash = calculate_book_hash(record)

        previous_hash = self.last_hashes.get(key)

        if previous_hash == book_hash:

            self.duplicate_records += 1

            return None

        self.last_hashes[key] = book_hash

        self.changed_records += 1

        return {
            **record,
            "book_hash": book_hash
        }

    def get_stats(self):

        duplicate_rate = (
            self.duplicate_records / self.total_records
            if self.total_records > 0
            else 0
        )

        return {
            "total_records": self.total_records,
            "changed_records": self.changed_records,
            "duplicate_records": self.duplicate_records,
            "duplicate_rate": duplicate_rate
        }

    def reset(self):

        self.last_hashes.clear()

        self.total_records = 0
        self.changed_records = 0
        self.duplicate_records = 0