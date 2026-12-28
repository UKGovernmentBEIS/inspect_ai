"""The HTTP tamper-evident store's server.

``create_app`` is the entry for a relay: a script that passes its own
``Backend`` and runs the app with uvicorn. `inspect log tamper-store serve`
runs it over a folder.
"""

from ._app import create_app
from ._backend import Backend, Entry
from ._tokens import Token

__all__ = ["Backend", "Entry", "Token", "create_app"]
