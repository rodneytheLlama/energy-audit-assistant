# WHERE THIS FITS: makes `web` a package and re-exports the one function other code needs, so callers can
# write `from energyaudit.web import create_app` instead of reaching into app.py.
# WHAT GOES IN, WHAT COMES OUT: nothing runs here; `create_app()` builds the whole Flask web application.
from .app import create_app

__all__ = ["create_app"]
