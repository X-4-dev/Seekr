"""Just enough of `beets.config` for autotag.sh's inline Python."""


class _View:
    def __init__(self, value):
        self._v = value

    def __getitem__(self, key):
        v = self._v.get(key) if isinstance(self._v, dict) else None
        return _View(v)

    def exists(self):
        return self._v is not None

    def get(self):
        return self._v

    def as_filename(self):
        return self._v

    def as_str_seq(self):
        return self._v.split() if isinstance(self._v, str) else list(self._v)


class _Config(_View):
    def config_dir(self):
        return "/home/debian/.config/beets"


config = _Config({
    "library": "/home/debian/beets/library.db",
    "directory": "/mnt/data/music",
    "plugins": "lyrics",
})
