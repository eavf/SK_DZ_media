"""app.py — vstupný bod webovej aplikácie (gunicorn app:app, lokálne python app.py). Kód stránok je v balíku web/."""
from web.core import app, settings

# import zaregistruje trasy, kontroly pred požiadavkou a premenné šablón
import web.auth  # noqa: F401  (prvý: kontrola prihlásenia platí pre všetky stránky)
import web.filters  # noqa: F401
import web.dashboard  # noqa: F401
import web.browse  # noqa: F401
import web.stats  # noqa: F401
import web.export  # noqa: F401
import web.article  # noqa: F401
import web.process  # noqa: F401
import web.sources  # noqa: F401
import web.users  # noqa: F401
import web.account  # noqa: F401
import web.settings_pages  # noqa: F401

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=settings.flask_port, debug=True)
