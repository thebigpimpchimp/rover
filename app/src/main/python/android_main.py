"""Starts spotseek's engine and screens inside the Android app (called by EngineService)."""
import os
import re
import sys

MUSIC = "/storage/emulated/0/Music"


def start(files_dir):
    home = os.path.join(files_dir, "spotseek")
    os.makedirs(home, exist_ok=True)
    err = os.path.join(home, "startup-error.txt")
    try:
        os.remove(err)
    except OSError:
        pass
    try:
        _start(files_dir, home)
    except BaseException:
        import traceback
        with open(err, "w", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        raise


def _start(files_dir, home):
    os.environ["SPOTSEEK_HOME"] = home      # settings, Spotify login and library index live here
    os.environ["SPOTSEEK_APP"] = "1"
    os.environ["SPOTSEEK_PORT"] = "8766"    # the port the app screen talks to (only reachable on the phone)
    os.environ.setdefault("HOME", files_dir)
    try:                                     # trusted certificates for HTTPS (Spotify)
        import certifi
        os.environ["SSL_CERT_FILE"] = certifi.where()
    except Exception:
        pass

    import spotseek_app
    pkg = os.path.dirname(spotseek_app.__file__)
    sys.path.insert(0, pkg)

    # first start: songs go to the phone's Music folder
    cfg = os.path.join(home, "config.toml")
    if not os.path.exists(cfg):
        with open(os.path.join(pkg, "config.example.toml"), encoding="utf-8") as f:
            text = f.read()
        text = re.sub(r'(?m)^download_dir = .*$', f'download_dir = "{MUSIC}/spotseek"', text)
        text = re.sub(r'(?m)^path = "~/storage/shared/Music/spotseek Playlists"$',
                      f'path = "{MUSIC}/spotseek Playlists"', text)
        with open(cfg, "w", encoding="utf-8") as f:
            f.write(text)

    sys.argv = ["server.py", "--no-open"]
    import server
    server.main()
