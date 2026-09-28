"""
The api_key values in config.ini, read ONE way by both processes.

This stack's control key is read by two processes: the daemon, which DECLARES it
to Seekr at check-in (config_loader -> soularr.fanout_api_key), and the API
sidecar, which ENFORCES it on /api/pause|resume|run|stop|import and /api/queue
(api.resolve_control_config). They used to parse the same line with different
rules -- the daemon through ExtendedInterpolation, the sidecar raw -- so any
`$` in the value made them disagree (config drive 2026-09-28, F-04):

  api_key = abc$def             daemon raised InterpolationSyntaxError
  api_key = abc$$def            declared abc$def, enforced abc$$def: every
                                fleet command 401s
  api_key = ${SOULARR_API_KEY}  (env unset) daemon raised, so the stack could
                                not start -- the form the shipped config documents

Now both expand environment variables once, when the file is read, and read the
key RAW (no configparser interpolation): `$` is an ordinary character in a key.

Flask-free on purpose: the daemon imports it, and api/__init__ imports Flask at
module level.
"""
import configparser
import logging
import os
import re

logger = logging.getLogger("soularr")

# A ${NAME} reference os.path.expandvars left alone because NAME is not set.
_UNRESOLVED = re.compile(r"\$\{\w+\}")


class EnvOnRead(configparser.Interpolation):
    """Expand environment variables once, at read time, and nothing on get.

    What soularr's EnvInterpolation does at read time, minus the
    ExtendedInterpolation on get, for the sidecar's own parser.
    """

    def before_read(self, parser, section, option, value):
        return os.path.expandvars(value)


def read_key(cfg, section, option="api_key"):
    """One api_key value: raw, stripped, "" when unset or an unresolved ${VAR}.

    `cfg` must expand env vars at read time (EnvOnRead, or config_loader's
    EnvInterpolation). An unresolved ${VAR} is treated as UNSET, with a warning,
    rather than used literally: a key that is the text "${SOULARR_API_KEY}" is
    guessable, and it is never what the operator meant.
    """
    value = cfg.get(section, option, raw=True, fallback="").strip()
    if _UNRESOLVED.search(value):
        logger.warning(
            "[%s] %s refers to an environment variable that is not set (%s); "
            "treating the key as unset.", section, option, value)
        return ""
    return value


def control_key(cfg):
    """This stack's inbound control key, or "" when none is configured.

    [API] api_key, else [WebUI] api_key (the section's old name, so an older
    config does not silently lose auth), else the SOULARR_API_KEY env var.
    """
    return (read_key(cfg, "API")
            or read_key(cfg, "WebUI")
            or os.environ.get("SOULARR_API_KEY", "").strip())
