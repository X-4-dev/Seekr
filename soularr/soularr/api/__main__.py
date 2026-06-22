"""
Entry point for the Soularr API server: ``python -m soularr.api``.

Mirrors soularr's own --config-dir/--var-dir conventions (defaulting to /data
under Docker, else the working directory) and serves the Flask app with
Waitress. Started in the background by run.sh when API_ENABLED is set.
"""
import os
import argparse

from waitress import serve

from soularr.utils import is_docker
from soularr.api import create_app, resolve_control_config


def parse_args():
    parser = argparse.ArgumentParser(description="Soularr API server: metrics and control for Seekr.")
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
    # ignore the flags that only apply to the main process so a shared "$@" (e.g.
    # an operator adding --daemon / --no-lock-file via the container command) can't
    # crash the API server on an "unrecognized arguments" argparse error.
    parser.add_argument("--no-lock-file", action="store_false", dest="lock_file", default=True,
                        help=argparse.SUPPRESS)
    parser.add_argument("--daemon", action="store_true", default=False,
                        help=argparse.SUPPRESS)
    return parser.parse_args()


def main():
    args = parse_args()
    # Resolve the inbound control secret (and open opt-in) for the mutating control
    # endpoints from config.ini [API] / the SOULARR_API_KEY env var.
    control_api_key, allow_open_control = resolve_control_config(args.config_dir)
    app = create_app(
        config_dir=args.config_dir, var_dir=args.var_dir,
        control_api_key=control_api_key, allow_open_control=allow_open_control,
    )
    serve(app, host=args.host, port=args.port, threads=16)


if __name__ == "__main__":
    main()
