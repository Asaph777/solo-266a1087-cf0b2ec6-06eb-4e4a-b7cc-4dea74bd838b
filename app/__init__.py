"""Cold-to-hot video retrieval API.

The package implements a small, auditable retrieval service:

* cold storage is an immutable local directory described by ``manifest.json``
  (size + SHA-256 for every recording);
* one recording keeps at most one usable **hot copy**: a request reuses a
  verified copy that has not started deletion, and concurrent requests share
  an in-flight cold->hot retrieval instead of duplicating it;
* every request is issued its own download **link** with its own TTL once the
  shared copy is verified and published; a failed copy reports the same error
  to every waiter, who may retry afterwards;
* the hot copy reserves the full size of the shared hot-disk quota before its
  temp file exists (the in-flight temp file counts against the reservation);
* an expired or released link immediately rejects new downloads — downloads
  already in progress run to completion;
* the copy (and its capacity) is reclaimed only after every link on it has
  expired and every in-flight download has finished; a new request that finds
  the old copy being deleted may wait for the deletion or, when capacity
  allows, fetch another copy — other videos are served normally meanwhile.
"""

__version__ = "1.1.0"
