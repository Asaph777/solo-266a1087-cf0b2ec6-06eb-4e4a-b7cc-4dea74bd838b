"""Cold-to-hot video retrieval API.

The package implements a small, auditable retrieval service:

* cold storage is an immutable local directory described by ``manifest.json``
  (size + SHA-256 for every recording);
* a retrieval request fully verifies the cold bytes, reserves shared hot-disk
  capacity (the in-flight temp file counts against the reservation), copies the
  recording to a hot temp file with a second streaming digest check and atomically
  renames it into place;
* the issued link is reusable until its TTL expires; expiry only blocks *new*
  downloads — downloads already in progress run to completion;
* the hot copy (and its capacity) is reclaimed only after every active download
  of that retrieval has finished and the link has expired.
"""

__version__ = "1.0.0"
