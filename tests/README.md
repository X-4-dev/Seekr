# Soularr test suite

Unit tests for the `soularr` package. The suite is fully self-contained: no real
slskd or discogsr instance is contacted, no real downloads happen, and
`time.sleep` is stubbed so polling loops run instantly.

## Running

```bash
pip install -r requirements-dev.txt
pytest                       # run everything
pytest --cov=soularr --cov-report=term-missing   # with coverage
```

Coverage is ~98% of the `soularr` package.

## How it works

`soularr` is a package whose submodules share one namespace (the top-level
`soularr` module): all configuration lives in module-level globals there and
slskd is reached through a single shared proxy object, with every submodule
referencing them as `soularr.<name>`. The tests take advantage of that:

- **`conftest.py`** — an autouse fixture resets every mutable global to a known
  default before each test and repoints all file-path globals at a per-test
  `tmp_path`. The `s` fixture is a handle to the imported module; `mock_slskd`
  swaps the global slskd proxy for a `MagicMock`.
- Pure logic (matching, filtering, version parsing, persistence) is tested
  directly.
- Network/filesystem-touching code is tested by patching `slskd`, `requests`,
  `music_tag`, `shutil`/`os`, or the relevant collaborator function.

## Layout

| File | Covers |
|------|--------|
| `test_matching.py` | `album_match`, `_match_ratio`, `album_track_num`, `verify_filetype` |
| `test_filtering.py` | `sanitize_folder_name`, `is_resource_fork`, `download_filter`, blacklist/`filter_list` |
| `test_persistence.py` | denylist, rejected users, rejection timestamps + decay, folder cache, grab list load/save |
| `test_slskd_interactions.py` | `cancel_and_delete`, `check_for_match`, enqueue, status, `downloads_all_done` |
| `test_search.py` | `search_for_album`, `try_enqueue`, `try_multi_enqueue`, `find_download`, `search_and_queue` |
| `test_import.py` | file move, tagging and staging (`process_completed_album` & helpers) |
| `test_monitoring.py` | `classify_album_state`, `monitor_downloads` (completion, stall, retry, reject) |
| `test_failures.py` | failure accounting, denylist updates, summary logging, `grab_most_wanted` |
| `test_discogsr.py` | `delete_from_wanted`, `get_records` |
| `test_utils.py` | docker detection, version checks, logging, the slskd proxy, env interpolation |
| `test_startup.py` | arg parsing, config/settings loading, init, resume, `main` |
| `test_edge_cases.py` | scattered error-handling branches |
