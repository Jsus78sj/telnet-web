"""Entry point used by the Android app (Chaquopy).

MainActivity.java calls start() on a background thread. It blocks for as long
as the Flask server runs.
"""
import logging
import os


def start(web_root, data_dir, port=8765):
    os.makedirs(data_dir, exist_ok=True)
    os.environ["TELNET_WEB_ROOT"] = str(web_root)
    os.environ["TELNET_WEB_DATA"] = str(data_dir)
    os.environ.setdefault("HOME", str(data_dir))

    import app as web  # imported only after the environment is ready

    log = logging.getLogger("telnet-web")
    web.boot()
    log.info("starting on 127.0.0.1:%s", port)
    web.app.run(host="127.0.0.1", port=int(port), threaded=True,
                debug=False, use_reloader=False)
