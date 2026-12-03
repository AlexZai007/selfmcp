# Server-side components run in Linux containers and use Unix sockets.
import sys

collect_ignore_glob = ["*"] if sys.platform == "win32" else []
