"""
Entry point for the Soularr WebUI: ``python -m soularr.webui``.

Mirrors soularr's own --config-dir/--var-dir conventions (defaulting to /data
under Docker, else the working directory) and serves the Flask app with
Waitress. Started in the background by run.sh when WEBUI_ENABLED is set.
"""
import os
import argparse

from waitress import serve

from soularr.utils import is_docker
from soularr.webui import create_app


def parse_args():
    parser = argparse.ArgumentParser(description="Soularr WebUI: log viewer and config editor.")
    default_data_directory = "/data" if is_docker() else os.getcwd()
    parser.add_argument(
        "-c", "--config-dir",
        default=default_data_directory, const=default_data_directory, nargs="?", type=str,
        help="Config directory (default: %(default)s)",
    )
    parser.add_argument(
        "-v", "--var-dir",
        default=default_data_directory, const=default_data_directory, nargs="?", type=str,
        help="Var directory (default: %(default)s)",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: %(default)s)")
    parser.add_argument("--port", default=8265, type=int, help="Listen port (default: %(default)s)")
    # soularr is launched with the same args (run.sh forwards "$@"); accept and
    # ignore the flags that only apply to the main process.
    parser.add_argument("--no-lock-file", action="store_false", dest="lock_file", default=True,
                        help=argparse.SUPPRESS)
    return parser.parse_args()


def main():
    args = parse_args()
    app = create_app(config_dir=args.config_dir, var_dir=args.var_dir)
    serve(app, host=args.host, port=args.port, threads=16)


if __name__ == "__main__":
    main()
