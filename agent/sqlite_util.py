# sqlite_util.py
#
# The one place SQLite connections are opened.

import sqlite3

# How long a request waits for another one's write to finish before giving
# up. Every write here is a few milliseconds, so this is only ever a backstop.
BUSY_TIMEOUT_SECONDS = 30


class ClosingConnection(sqlite3.Connection):
    """
    sqlite3's own `with conn:` commits or rolls back but leaves the file
    open until garbage collection gets to it. Here it closes as well.
    """

    def __exit__(self, *exc_info):
        try:
            return super().__exit__(*exc_info)
        finally:
            self.close()


def connect(path):
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    return conn
