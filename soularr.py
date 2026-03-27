#!/usr/bin/env python
import argparse
import math
import re
import os
import sys
import time
import shutil
import difflib
import configparser
import logging
import json
from datetime import datetime
import copy
import music_tag
import slskd_api
from pyarr import LidarrAPI
import requests
import threading
class EnvInterpolation(configparser.ExtendedInterpolation):
    """
    Interpolation which expands environment variables in values.
    Borrowed from https://stackoverflow.com/a/68068943
    """
    def before_read(self, parser, section, option, value):
        value = super().before_read(parser, section, option, value)
        return os.path.expandvars(value)
# Allows backwards compatibility for users updating an older version of Soularr
# without using the new [Logging] section in the config.ini file.
DEFAULT_LOGGING_CONF = {
    "level": "INFO",
    "format": "[%(levelname)s|%(module)s|L%(lineno)d] %(asctime)s: %(message)s",
    "datefmt": "%Y-%m-%dT%H:%M:%S%z",
}
# === API Clients & Logging ===
lidarr = None
slskd = None
config = None
logger = logging.getLogger("soularr")
# === Configuration Constants ===
slskd_api_key = None
lidarr_api_key = None
lidarr_download_dir = None
slskd_download_dir = None
lidarr_host_url = None
slskd_host_url = None
delete_searches = None
stalled_speed_threshold = None
stalled_speed_polls = None
slskd_url_base = None
ignored_users = []
search_type = None
search_source = None
download_filtering = None
use_extension_whitelist = None
extensions_whitelist = []
search_sources = []
minimum_match_ratio = None
page_size = None
remove_wanted_on_failure = None
enable_search_denylist = None
max_search_failures = None
max_user_rejections = None
use_most_common_tracknum = None
allow_multi_disc = None
accepted_countries = []
skip_region_check = None
accepted_formats = []
allowed_filetypes = []
lock_file_path = None
config_file_path = None
failure_file_path = None
current_page_file_path = None
denylist_file_path = None
search_blacklist = []
# === Runtime State & Caches ===
search_cache = {}
folder_cache = {}
broken_user = []
user_load = {}
user_rejection_count = {}
rejected_users_path = None
folder_cache_path = None
grab_list_file_path = None


# ===========================================================================
# Matching & Filtering
# ===========================================================================

def album_match(lidarr_tracks, slskd_tracks, username, filetype):
    counted = []
    total_match = 0.0
    lidarr_album = lidarr.get_album(lidarr_tracks[0]["albumId"])
    lidarr_album_name = lidarr_album["title"]
    for lidarr_track in lidarr_tracks:
        lidarr_filename = lidarr_track["title"] + "." + filetype.split(" ")[0]
        best_match = 0.0
        for slskd_track in slskd_tracks:
            slskd_filename = slskd_track["filename"]
            # Try to match the ratio with the exact filenames
            ratio = difflib.SequenceMatcher(None, lidarr_filename, slskd_filename).ratio()
            # If ratio is a bad match try and split off (with " " as the separator) the garbage at the start of the slskd_filename and try again
            ratio = check_ratio(" ", ratio, lidarr_filename, slskd_filename)
            # Same but with "_" as the separator
            ratio = check_ratio("_", ratio, lidarr_filename, slskd_filename)
            # Same checks but preappend album name.
            ratio = check_ratio("", ratio, lidarr_album_name + " " + lidarr_filename, slskd_filename)
            ratio = check_ratio(" ", ratio, lidarr_album_name + " " + lidarr_filename, slskd_filename)
            ratio = check_ratio("_", ratio, lidarr_album_name + " " + lidarr_filename, slskd_filename)
            if ratio > best_match:
                best_match = ratio
        if best_match > minimum_match_ratio:
            counted.append(lidarr_filename)
            total_match += best_match
    if len(counted) == len(lidarr_tracks) and len(counted) > 0:
        logger.info(f"Found match from user: {username} for {len(counted)} tracks! Track attributes: {filetype}")
        logger.info(f"Average sequence match ratio: {total_match / len(counted)}")
        logger.info("SUCCESSFUL MATCH")
        return True
    return False


def check_ratio(separator, ratio, lidarr_filename, slskd_filename):
    if ratio < minimum_match_ratio:
        if separator != "":
            lidarr_filename_word_count = len(lidarr_filename.split()) * -1
            truncated_slskd_filename = " ".join(slskd_filename.split(separator)[lidarr_filename_word_count:])
            ratio = difflib.SequenceMatcher(None, lidarr_filename, truncated_slskd_filename).ratio()
        else:
            ratio = difflib.SequenceMatcher(None, lidarr_filename, slskd_filename).ratio()
        return ratio
    return ratio


def album_track_num(directory):
    files = directory["files"]
    allowed_filetypes_no_attributes = [item.split(" ")[0] for item in allowed_filetypes]
    count = 0
    index = -1
    filetype = ""
    for file in files:
        if file["filename"].split(".")[-1] in allowed_filetypes_no_attributes:
            new_index = allowed_filetypes_no_attributes.index(file["filename"].split(".")[-1])
            if index == -1:
                index = new_index
                filetype = allowed_filetypes_no_attributes[index]
            elif new_index != index:
                filetype = ""
                break
            count += 1
    return_data = {"count": count, "filetype": filetype}
    return return_data


def sanitize_folder_name(folder_name):
    valid_characters = re.sub(r'[<>:."/\\|?*]', "", folder_name)
    return valid_characters.strip()


RESOURCE_FORK_PATTERNS = ("@SynoResource", "@eaDir", "._")

def is_resource_fork(filename):
    """Returns True for Synology and macOS resource fork files that should never be downloaded."""
    bare = filename.split("\\")[-1]
    return any(bare.startswith(p) or bare.endswith(p) for p in RESOURCE_FORK_PATTERNS)


def download_filter(allowed_filetype, directory):
    """
    Filters the directory listing from SLSKD using the filetype whitelist.
    If not using the whitelist it will only return the audio files of the allowed filetype.
    This is to prevent downloading m3u,cue,txt,jpg,etc. files that are sometimes stored in
    the same folders as the music files.
    """
    logger.debug("download_filtering")
    # Always strip resource fork files regardless of download_filtering setting
    resource_forks = [f["filename"] for f in directory["files"] if is_resource_fork(f["filename"])]
    if resource_forks:
        logger.debug(f"Stripping resource fork files: {resource_forks}")
        directory["files"] = [f for f in directory["files"] if f["filename"] not in resource_forks]
    if download_filtering:
        whitelist = []
        if use_extension_whitelist:
            whitelist = copy.deepcopy(extensions_whitelist)
        whitelist.append(allowed_filetype.split(" ")[0])
        unwanted = []
        logger.debug(f"Accepted extensions: {whitelist}")
        for file in directory["files"]:
            for extension in whitelist:
                if file["filename"].split(".")[-1].lower() == extension.lower():
                    break
            else:
                unwanted.append(file["filename"])
                logger.debug(f"Unwanted file: {file['filename']}")
        if len(unwanted) > 0:
            temp = []
            logger.debug(f"Unwanted Files: {unwanted}")
            for file in directory["files"]:
                if file["filename"] not in unwanted:
                    logger.debug(f"Added file to queue: {file['filename']}")
                    temp.append(file)
            directory["files"] = temp
            for files in temp:
                logger.debug(f"File in final list: {files['filename']}")
            return directory
    return directory


def is_blacklisted(title: str) -> bool:
    blacklist = config.get("Search Settings", "title_blacklist", fallback="").lower().split(",")
    for word in blacklist:
        if word != "" and word in title.lower():
            logger.info(f"Skipping {title} due to blacklisted word: {word}")
            return True
    return False


def filter_list(albums):
    if enable_search_denylist:
        temp_list = []
        denylist = load_search_denylist(denylist_file_path)
        for album in albums:
            if not is_search_denylisted(denylist, album["id"], max_search_failures):
                temp_list.append(copy.deepcopy(album))
            else:
                logger.info(
                    f"Skipping denylisted album: {album['artist']['artistName']} - {album['title']} (ID: {album['id']})")
                # Always unmonitor denylisted albums unconditionally
                try:
                    album_data = lidarr.get_album(album["id"])
                    album_data["monitored"] = False
                    lidarr.upd_album(album_data)
                    logger.info(f"Unmonitored in Lidarr: {album['artist']['artistName']} - {album['title']}")
                except Exception:
                    logger.exception(f"Failed to unmonitor album in Lidarr: {album['title']}")
    else:
        temp_list = copy.deepcopy(albums)
    list_to_download = []
    for album in temp_list:
        if is_blacklisted(album["title"]):
            logger.info(f"Skipping blacklisted album: {album['artist']['artistName']} - {album['title']} (ID: {album['id']}")
            continue
        else:
            list_to_download.append(album)
    if len(list_to_download) > 0:
        return list_to_download
    else:
        return None


# ===========================================================================
# Release Selection
# ===========================================================================

def release_trackcount_mode(releases):
    track_count = {}
    for release in releases:
        trackcount = release["trackCount"]
        if trackcount in track_count:
            track_count[trackcount] += 1
        else:
            track_count[trackcount] = 1
    most_common_trackcount = None
    max_count = 0
    for trackcount, count in track_count.items():
        if count > max_count:
            max_count = count
            most_common_trackcount = trackcount
    return most_common_trackcount


def choose_release(artist_name, releases):
    most_common_trackcount = release_trackcount_mode(releases)
    for release in releases:
        country = release["country"][0] if release["country"] else None
        if len(release["format"]) > 1 and release["format"][1] == "x" and allow_multi_disc:
            format_accepted = release["format"].split("x", 1)[1] in accepted_formats
        else:
            format_accepted = release["format"] in accepted_formats
        if use_most_common_tracknum:
            if release["trackCount"] == most_common_trackcount:
                track_count_bool = True
            else:
                track_count_bool = False
        else:
            track_count_bool = True
        if (skip_region_check or country in accepted_countries) and format_accepted and release["status"] == "Official" and track_count_bool:
            logger.info(
                ", ".join(
                    [
                        f"Selected release for {artist_name}: {release['status']}",
                        str(country),
                        release["format"],
                        f"Mediums: {release['mediumCount']}",
                        f"Tracks: {release['trackCount']}",
                        f"ID: {release['id']}",
                    ]
                )
            )
            return release
    if use_most_common_tracknum:
        for release in releases:
            if release["trackCount"] == most_common_trackcount:
                logger.info(f"Falling back to release for {artist_name}: ID: {release['id']}, Tracks: {release['trackCount']}")
                return release
        else:
            default_release = releases[0]
    else:
        default_release = releases[0]
    logger.info(f"Falling back to default release for {artist_name}: ID: {default_release['id']}, Tracks: {default_release['trackCount']}")
    return default_release


def verify_filetype(file, allowed_filetype):
    current_filetype = file["filename"].split(".")[-1]
    bitdepth = None
    samplerate = None
    bitrate = None
    if "bitRate" in file:
        bitrate = file["bitRate"]
    if "sampleRate" in file:
        samplerate = file["sampleRate"]
    if "bitDepth" in file:
        bitdepth = file["bitDepth"]
    # Check if the types match up for the current files type and the current type from the config
    if current_filetype == allowed_filetype.split(" ")[0]:
        # Check if the current type from the config specifies other attributes than the filetype (bitrate etc)
        if " " in allowed_filetype:
            selected_attributes = allowed_filetype.split(" ")[1]
            # If it is a bitdepth/samplerate pair instead of a simple bitrate
            if "/" in selected_attributes:
                selected_bitdepth = selected_attributes.split("/")[0]
                try:
                    selected_samplerate = str(int(float(selected_attributes.split("/")[1]) * 1000))
                except (ValueError, IndexError):
                    logger.warning("Invalid samplerate in selected_attributes")
                    return False
                if bitdepth and samplerate:
                    if str(bitdepth) == str(selected_bitdepth) and str(samplerate) == str(selected_samplerate):
                        return True
                else:
                    return False
            # If it is a bitrate
            else:
                selected_bitrate = selected_attributes
                if bitrate:
                    if str(bitrate) == str(selected_bitrate):
                        return True
                else:
                    return False
        # If no bitrate or other info then it is a match so return true
        else:
            return True
    else:
        return False


# ===========================================================================
# SLSKD Interactions
# ===========================================================================

def cancel_and_delete(files):
    for file in files:
        try:
            slskd.transfers.cancel_download(username=file["username"], id=file["id"])
        except Exception:
            logger.warning(f"Failed to cancel download {file['filename']} for {file['username']}", exc_info=True)
        delete_dir = file["file_dir"].split("\\")[-1]
        delete_path = os.path.join(slskd_download_dir, delete_dir)
        if os.path.exists(delete_path):
            try:
                shutil.rmtree(delete_path)
            except Exception:
                logger.warning(f"Failed to delete directory {delete_path}", exc_info=True)


def check_for_match(tracks, allowed_filetype, file_dirs, username):
    """
    Does the actual match checking on a single disk/album.
    """
    logger.debug(f"Current broken users {broken_user}")
    if username in broken_user:
        return False, {}, ""
    for file_dir in file_dirs:
        if username not in folder_cache:
            logger.debug(f"Add user to cache: {username}")
            folder_cache[username] = {}
        if file_dir not in folder_cache[username]:
            logger.info(f"User: {username} Folder: {file_dir} not in cache. Fetching from SLSKD")
            version = slskd.application.version()
            version_check = slskd_version_check(version)
            if not version_check:
                logger.info(f"Error checking slskd version number: {version}. Version check > 0.22.2: {version_check}. This would most likely be fixed by updating your slskd.")
            try:
                if version_check:
                    directory = slskd.users.directory(username=username, directory=file_dir)[0]
                else:
                    directory = slskd.users.directory(username=username, directory=file_dir)
            except requests.exceptions.HTTPError as e:
                # SLSKD returns a 500 when it cannot parse or resolve a peer's directory
                # path (e.g. malformed paths like @@uvcff\...). This is a known peer-side
                # issue, not a connectivity problem, so skip this folder without marking
                # the user broken and without printing a full traceback.
                logger.warning(
                    f'SLSKD returned HTTP {e.response.status_code} fetching directory '
                    f'"{file_dir}" from "{username}" — skipping this folder.'
                )
                continue
            except Exception:
                logger.exception(f'Error getting directory from user: "{username}"')
                broken_user.append(username)
                logger.debug(f"Updated broken users {broken_user}")
                return False, {}, ""
            folder_cache[username][file_dir] = copy.deepcopy(directory)
        else:
            logger.debug(f"User: {username} Folder: {file_dir} in cache. Using cached value")
            directory = copy.deepcopy(folder_cache[username][file_dir])
        track_num = len(tracks)
        tracks_info = album_track_num(directory)
        if tracks_info["count"] == track_num and tracks_info["filetype"] != "":
            if album_match(tracks, directory["files"], username, allowed_filetype):
                return True, directory, file_dir
            else:
                continue
    return False, {}, ""


def slskd_do_enqueue(username, files, file_dir):
    """
    Takes a list of files to download and returns a list of files that were successfully added to the download queue.
    It also adds to each file the details needed to track that specific file.
    After enqueue, any files SLSKD queued from the same directory that weren't in the requested
    list (e.g. .nfo, .jpg queued because SLSKD operates at directory level) are cancelled.
    """
    downloads = []
    try:
        enqueue = slskd.transfers.enqueue(username=username, files=files)
    except Exception:
        logger.debug("Enqueue failed", exc_info=True)
        return None
    if enqueue:
        time.sleep(5)
        try:
            download_list = slskd.transfers.get_downloads(username=username)
        except Exception:
            logger.warning(f"Failed to get download status for {username} after enqueue", exc_info=True)
            return None
        requested_filenames = {f["filename"] for f in files}
        for directory in download_list["directories"]:
            if directory["directory"] == file_dir:
                for slskd_file in directory["files"]:
                    if slskd_file["filename"] in requested_filenames:
                        # This is a file we wanted — track it
                        file_details = {}
                        file_details["filename"] = slskd_file["filename"]
                        file_details["id"] = slskd_file["id"]
                        file_details["file_dir"] = file_dir
                        file_details["username"] = username
                        file_details["size"] = slskd_file["size"]
                        downloads.append(file_details)
                    else:
                        # SLSKD queued this file but we didn't request it — cancel it
                        logger.debug(f"Cancelling unrequested file: {slskd_file['filename']}")
                        try:
                            slskd.transfers.cancel_download(username=username, id=slskd_file["id"])
                        except Exception:
                            logger.debug(f"Could not cancel unrequested file: {slskd_file['filename']}", exc_info=True)
        return downloads
    else:
        return None


def slskd_download_status(downloads):
    """
    Takes a list of files and gets the status of each file and packs it into the file object.
    """
    ok = True
    for file in downloads:
        try:
            status = slskd.transfers.get_download(file["username"], file["id"])
            file["status"] = status
        except Exception:
            logger.exception(f"Error getting download status of {file['filename']}")
            file["status"] = None
            ok = False
    return ok


def downloads_all_done(downloads):
    """
    Checks the status of all the files in an album and returns a flag if all done as well
    as returning a list of files with errors to check and how many files are in "Queued, Remotely".
    """
    all_done = True
    error_list = []
    remote_queue = 0
    for file in downloads:
        if file["status"] is not None:
            if not file["status"]["state"] == "Completed, Succeeded":
                all_done = False
            if file["status"]["state"] in [
                "Completed, Cancelled",
                "Completed, TimedOut",
                "Completed, Errored",
                "Completed, Rejected",
                "Completed, Aborted",
            ]:
                error_list.append(file)
            if file["status"]["state"] == "Queued, Remotely":
                remote_queue += 1
    if not len(error_list) > 0:
        error_list = None
    return all_done, error_list, remote_queue


# ===========================================================================
# Search & Enqueue
# ===========================================================================

def search_for_album(album):
    album_title = album["title"]
    artist_name = album["artist"]["artistName"]
    album_id = album["id"]
    if len(album_title) == 1:
        query = artist_name + " " + album_title
    else:
        query = artist_name + " " + album_title if config.getboolean("Search Settings", "album_prepend_artist", fallback=False) else album_title
    original_query = query
    for word in search_blacklist:
        if word:
            pattern = re.compile(re.escape(word), re.IGNORECASE)
            query = pattern.sub("", query)
    # Clean up double spaces
    query = " ".join(query.split())
    if query != original_query:
        logger.info(f"Filtered search query: '{original_query}' -> '{query}'")
    logger.info(f"Searching for album: {query}")
    try:
        search = slskd.searches.search_text(
            searchText=query,
            searchTimeout=config.getint("Search Settings", "search_timeout", fallback=5000),
            filterResponses=True,
            maximumPeerQueueLength=config.getint("Search Settings", "maximum_peer_queue", fallback=50),
            minimumPeerUploadSpeed=config.getint("Search Settings", "minimum_peer_upload_speed", fallback=0),
        )
    except Exception:
        logger.exception(f"Failed to perform search via SLSKD: {query}")
        return False
    # Add timeout here to increase reliability with Slskd. Sometimes it doesn't update search status fast enough.
    time.sleep(5)
    start_time = time.time()
    while True:
        if slskd.searches.state(search["id"], False)["state"] != "InProgress":
            break
        time.sleep(1)
        if (time.time() - start_time) > config.getint("Search Settings", "search_timeout", fallback=5000) / 1000:
            logger.error("Failed to perform search via SLSKD due to timeout on search results.")
            if delete_searches:
                try:
                    slskd.searches.delete(search["id"])
                except Exception:
                    logger.warning(f"Failed to delete timed-out search {search['id']} from SLSKD", exc_info=True)
            return False
    search_results = slskd.searches.search_responses(search["id"])
    logger.info(f"Search returned {len(search_results)} results")
    if delete_searches:
        try:
            slskd.searches.delete(search["id"])
            logger.debug(f"Deleted search: {search['id']}")
        except Exception:
            logger.warning(f"Failed to delete search {search['id']} from SLSKD", exc_info=True)
    if not len(search_results) > 0:
        return False
    if album_id not in search_cache:
        search_cache[album_id] = {}
    for result in search_results:
        username = result["username"]
        if username not in search_cache[album_id]:
            search_cache[album_id][username] = {}
        search_cache[album_id][username]["uploadSpeed"] = result.get("uploadSpeed", 0)
        search_cache[album_id][username]["hasFreeUploadSlot"] = result.get("hasFreeUploadSlot", False)
        logger.debug(f"Caching and truncating results for user: {username}")
        init_files = result["files"]
        for file in init_files:
            file_dir = file["filename"].rsplit("\\", 1)[0]
            for allowed_filetype in allowed_filetypes:
                if verify_filetype(file, allowed_filetype):
                    if allowed_filetype not in search_cache[album_id][username]:
                        search_cache[album_id][username][allowed_filetype] = []
                    if file_dir not in search_cache[album_id][username][allowed_filetype]:
                        search_cache[album_id][username][allowed_filetype].append(file_dir)
    return True


def try_enqueue(all_tracks, results, allowed_filetype):
    """
    Single album match and enqueue.
    Collects all valid matches then picks the least-loaded user
    to distribute bandwidth across peers.
    """
    candidates = []
    for username in results:
        if username in ignored_users:
            logger.debug(f"Skipping ignored user: {username}")
            continue
        if allowed_filetype not in results[username]:
            continue
        logger.debug(f"Parsing result from user: {username}")
        file_dirs = results[username][allowed_filetype]
        found, directory, file_dir = check_for_match(all_tracks, allowed_filetype, file_dirs, username)
        if found:
            candidates.append((username, directory, file_dir))
    if not candidates:
        album = lidarr.get_album(all_tracks[0]["albumId"])
        logger.debug(f"No candidates found for release of {album['artist']['artistName']} - {album['title']}")
        return False, None
    # Sort candidates by: current load (asc), free slot (free first), upload speed (fastest first), username (stable)
    candidates.sort(key=lambda c: (
        user_load.get(c[0], 0),
        not results[c[0]].get("hasFreeUploadSlot", False),
        -results[c[0]].get("uploadSpeed", 0),
        c[0],
    ))
    logger.info(
        f"Found {len(candidates)} candidate(s), selecting least-loaded: "
        f"{candidates[0][0]} (load {user_load.get(candidates[0][0], 0)}, "
        f"speed {results[candidates[0][0]].get('uploadSpeed', 0)}, "
        f"free slot {results[candidates[0][0]].get('hasFreeUploadSlot', False)})"
    )
    for username, directory, file_dir in candidates:
        directory = download_filter(allowed_filetype, directory)
        for i in range(len(directory["files"])):
            directory["files"][i]["filename"] = file_dir + "\\" + directory["files"][i]["filename"]
        try:
            downloads = slskd_do_enqueue(username=username, files=directory["files"], file_dir=file_dir)
            if downloads is not None and len(downloads) > 0:
                user_load[username] = user_load.get(username, 0) + 1
                logger.info(f"Assigned to user: {username} (load now {user_load[username]})")
                return True, downloads
            else:
                album = lidarr.get_album(all_tracks[0]["albumId"])
                logger.info(
                    f"Failed to enqueue download to slskd for "
                    f"{album['artist']['artistName']} - {album['title']} from {username}, trying next candidate..."
                )
        except Exception as e:
            album = lidarr.get_album(all_tracks[0]["albumId"])
            logger.warning(f"Exception enqueueing tracks: {e}")
            logger.info(
                f"Exception enqueueing download to slskd for "
                f"{album['artist']['artistName']} - {album['title']} from {username}, trying next candidate..."
            )
    album = lidarr.get_album(all_tracks[0]["albumId"])
    logger.info(f"All candidates exhausted for {album['artist']['artistName']} - {album['title']}")
    return False, None


def try_multi_enqueue(release, all_tracks, results, allowed_filetype):
    """
    Multi-disk/media path. Collects all valid per-disk candidates
    and assigns each disk to the least-loaded available user.
    """
    split_release = []
    tmp_results = copy.deepcopy(results)
    for media in release["media"]:
        disk = {}
        disk["source"] = None
        disk["tracks"] = []
        disk["disk_no"] = media["mediumNumber"]
        disk["disk_count"] = len(release["media"])
        for track in all_tracks:
            if track["mediumNumber"] == media["mediumNumber"]:
                disk["tracks"].append(track)
        split_release.append(disk)
    total = len(split_release)
    for disk in split_release:
        disk_candidates = []
        for username in tmp_results:
            if username in ignored_users:
                logger.debug(f"Skipping ignored user: {username}")
                continue
            if allowed_filetype not in tmp_results[username]:
                continue
            file_dirs = results[username][allowed_filetype]
            found, directory, file_dir = check_for_match(disk["tracks"], allowed_filetype, file_dirs, username)
            if found:
                disk_candidates.append((username, directory, file_dir))
        if not disk_candidates:
            return False, None
        disk_candidates.sort(key=lambda c: (
            user_load.get(c[0], 0),
            not results[c[0]].get("hasFreeUploadSlot", False),
            -results[c[0]].get("uploadSpeed", 0),
            c[0],
        ))
        logger.info(
            f"Disk {disk['disk_no']}: {len(disk_candidates)} candidate(s), "
            f"selecting least-loaded: {disk_candidates[0][0]} (load {user_load.get(disk_candidates[0][0], 0)}, "
            f"speed {results[disk_candidates[0][0]].get('uploadSpeed', 0)}, "
            f"free slot {results[disk_candidates[0][0]].get('hasFreeUploadSlot', False)})"
        )
        assigned = False
        for username, directory, file_dir in disk_candidates:
            directory = download_filter(allowed_filetype, directory)
            disk["source"] = (username, directory, file_dir)
            assigned = True
            logger.info(f"Disk {disk['disk_no']} assigned to user: {username} (load {user_load.get(username, 0)})")
            break
        if not assigned:
            return False, None
    # All disks have a source — enqueue them
    all_downloads = []
    enqueued = 0
    for disk in split_release:
        username, directory, file_dir = disk["source"]
        for i in range(len(directory["files"])):
            directory["files"][i]["filename"] = file_dir + "\\" + directory["files"][i]["filename"]
        try:
            downloads = slskd_do_enqueue(username=username, files=directory["files"], file_dir=file_dir)
            if downloads is not None and len(downloads) > 0:
                for file in downloads:
                    file["disk_no"] = disk["disk_no"]
                    file["disk_count"] = disk["disk_count"]
                all_downloads.extend(downloads)
                user_load[username] = user_load.get(username, 0) + 1
                enqueued += 1
            else:
                album = lidarr.get_album(all_tracks[0]["albumId"])
                logger.info(
                    f"Failed to enqueue download to slskd for "
                    f"{album['artist']['artistName']} - {album['title']} from {username}"
                )
                if len(all_downloads) > 0:
                    cancel_and_delete(all_downloads)
                return False, None
        except Exception:
            album = lidarr.get_album(all_tracks[0]["albumId"])
            logger.exception("Exception enqueueing tracks")
            logger.info(
                f"Exception enqueueing download to slskd for "
                f"{album['artist']['artistName']} - {album['title']} from {username}"
            )
            if len(all_downloads) > 0:
                cancel_and_delete(all_downloads)
            return False, None
    if enqueued == total:
        return True, all_downloads
    else:
        if len(all_downloads) > 0:
            cancel_and_delete(all_downloads)
        return False, None


def find_download(album, grab_list):
    """
    This does the main loop over search results and user directories.
    It has two paths it can take: one is the "single album" path,
    the other is the multi-media path.
    """
    album_id = album["id"]
    artist_name = album["artist"]["artistName"]
    artist_id = album["artistId"]
    results = search_cache[album_id]
    for allowed_filetype in allowed_filetypes:
        logger.info(f"Checking for Quality: {allowed_filetype}")
        releases = lidarr.get_album(album_id)["releases"]
        num_releases = len(releases)
        for _ in range(0, num_releases):
            if len(releases) == 0:
                break
            release = choose_release(artist_name, releases)
            releases.remove(release)
            release_id = release["id"]
            all_tracks = lidarr.get_tracks(artistId=artist_id, albumId=album_id, albumReleaseId=release_id)
            found, downloads = try_enqueue(all_tracks, results, allowed_filetype)
            if found:
                grab_list[album_id] = {}
                grab_list[album_id]["files"] = downloads
                grab_list[album_id]["filetype"] = allowed_filetype
                grab_list[album_id]["title"] = album["title"]
                grab_list[album_id]["artist"] = artist_name
                grab_list[album_id]["year"] = album["releaseDate"][0:4]
                return True
            elif len(release["media"]) > 1:
                found, downloads = try_multi_enqueue(release, all_tracks, results, allowed_filetype)
                if found:
                    grab_list[album_id] = {}
                    grab_list[album_id]["files"] = downloads
                    grab_list[album_id]["filetype"] = allowed_filetype
                    grab_list[album_id]["title"] = album["title"]
                    grab_list[album_id]["artist"] = artist_name
                    grab_list[album_id]["year"] = album["releaseDate"][0:4]
                    return True
    logger.info(f"No valid match found across all releases for {album['title']} - {artist_name}")
    return False


def unmonitor_album_in_lidarr(album, reason_log_prefix):
    """Unmonitors an album in Lidarr and logs the result."""
    try:
        album_data = lidarr.get_album(album["id"])
        album_data["monitored"] = False
        lidarr.upd_album(album_data)
        logger.info(f"{reason_log_prefix}: {album['artist']['artistName']} - {album['title']}")
    except Exception:
        logger.exception(f"Failed to unmonitor album in Lidarr: {album['title']}")


def search_and_queue(albums):
    grab_list = {}
    failed_grab = []
    failed_search = []
    for album in albums:
        if search_for_album(album):
            if not find_download(album, grab_list):
                failed_grab.append(album)
                unmonitor_album_in_lidarr(album, "Unmonitored in Lidarr (no match found)")
        else:
            failed_search.append(album)
            unmonitor_album_in_lidarr(album, "Unmonitored in Lidarr (no search results)")
    return grab_list, failed_search, failed_grab


# ===========================================================================
# Import & Post-Download Processing
# ===========================================================================

def move_failed_import(src_path):
    failed_imports_dir = os.path.join(slskd_download_dir, "failed_imports")
    if not os.path.exists(failed_imports_dir):
        os.makedirs(failed_imports_dir)
    folder_name = os.path.basename(src_path)
    target_path = os.path.join(failed_imports_dir, folder_name)
    counter = 1
    while os.path.exists(target_path):
        target_path = os.path.join(failed_imports_dir, f"{folder_name}_{counter}")
        counter += 1
    if os.path.exists(src_path):
        shutil.move(src_path, target_path)
        logger.info(f"Failed import moved to: {target_path}")


def move_files_to_import_folder(album_data, import_folder_fullpath, failed_grab):
    """
    Moves all album files into the staging import folder.
    Returns (rm_dirs, success). On failure, rolls back all moved files and cleans up.
    """
    rm_dirs = []
    moved_files_history = []
    for file in album_data["files"]:
        file_folder = file["file_dir"].split("\\")[-1]
        filename = file["filename"].split("\\")[-1]
        src_folder = os.path.join(slskd_download_dir, file_folder)
        if src_folder not in rm_dirs:
            rm_dirs.append(src_folder)
        src_file = os.path.join(src_folder, filename)
        if "disk_no" in file and "disk_count" in file and file["disk_count"] > 1:
            filename = f"Disk {file['disk_no']} - {filename}"
        dst_file = os.path.join(import_folder_fullpath, filename)
        file["import_path"] = dst_file
        try:
            shutil.move(src_file, dst_file)
            moved_files_history.append((src_file, dst_file))
        except FileNotFoundError:
            # Source file is missing — most likely already moved by an external
            # tool (e.g. beets). Log a clean warning and skip this file so the
            # rest of the album can still be imported normally.
            logger.warning(
                f"Source file not found, skipping (may have been imported externally): {src_file}"
            )
            continue
        except Exception:
            logger.exception(f"Failed to move: {file['filename']} to temp location for import into Lidarr. Rolling back...")
            for src, dst in reversed(moved_files_history):
                try:
                    shutil.move(dst, src)
                except Exception:
                    logger.exception(f"Critical failure during rollback: could not move {dst} back to {src}")
            try:
                os.rmdir(import_folder_fullpath)
            except OSError:
                logger.warning(f"Could not remove temp import directory {import_folder_fullpath}")
            try:
                failed_grab.append(lidarr.get_album(album_data["album_id"]))
            except Exception:
                logger.warning(
                    f"Could not fetch album {album_data['album_id']} from Lidarr (may have been deleted). "
                    "Skipping failed_grab entry."
                )
            return rm_dirs, False
    return rm_dirs, True


def cleanup_source_dirs(rm_dirs, import_folder_fullpath):
    """Removes source directories after a successful file move, skipping non-empty ones."""
    for rm_dir in rm_dirs:
        if not rm_dir == import_folder_fullpath:
            try:
                os.rmdir(rm_dir)
            except OSError:
                logger.warning(f"Skipping removal of {rm_dir} because it's not empty.")


def write_audio_tags(album_data):
    """Writes album-level metadata tags to all audio files in the import folder."""
    audio_extension = album_data["filetype"].split(" ")[0]
    for file in album_data["files"]:
        if not file["import_path"].lower().endswith(f".{audio_extension}"):
            logger.debug(f"Skipping tag writing for non-audio file: {file['import_path']}")
            continue
        try:
            song = music_tag.load_file(file["import_path"])
            if "disk_no" in file:
                song["discnumber"] = file["disk_no"]
                song["totaldiscs"] = file["disk_count"]
            song["albumartist"] = album_data["artist"]
            song["album"] = album_data["title"]
            song.save()
        except Exception:
            logger.exception(f"Error writing tags for: {file['import_path']}")


def trigger_lidarr_import(album_data, failed_grab):
    """
    Issues a DownloadedAlbumsScan command to Lidarr and waits for completion.
    Moves the folder to failed_imports/ if Lidarr reports a failure.
    """
    command = lidarr.post_command(
        name="DownloadedAlbumsScan",
        path=album_data["import_folder"],
    )
    logger.info(f"Starting Lidarr import for: {album_data['title']} ID: {command['id']}")
    poll_start = time.time()
    current_task = None
    while True:
        try:
            current_task = lidarr.get_command(command["id"])
        except Exception:
            logger.warning(f"Error polling Lidarr command {command['id']}, will retry...")
            time.sleep(2)
            continue
        if current_task["status"] in ("completed", "failed"):
            break
        if (time.time() - poll_start) > 300:
            logger.error(
                f"Timed out waiting for Lidarr import command {command['id']} after 300s. "
                "The import folder may need manual attention."
            )
            return
        time.sleep(2)
    try:
        logger.info(f"{current_task['commandName']} {current_task['message']} from: {current_task['body']['path']}")
        if "Failed" in current_task["message"]:
            move_failed_import(current_task["body"]["path"])
            try:
                failed_grab.append(lidarr.get_album(album_data["album_id"]))
            except Exception:
                logger.warning(
                    f"Could not fetch album {album_data['album_id']} from Lidarr (may have been deleted). "
                    "Skipping failed_grab entry."
                )
    except Exception:
        logger.exception("Error printing lidarr task message")
        logger.error(current_task)


def process_completed_album(album_data, failed_grab):
    import_folder_name = sanitize_folder_name(album_data["artist"] + " - " + album_data["title"] + " (" + album_data["year"] + ")")
    import_folder_fullpath = os.path.join(slskd_download_dir, import_folder_name)
    lidarr_import_fullpath = os.path.join(lidarr_download_dir, import_folder_name)
    album_data["import_folder"] = lidarr_import_fullpath
    if not os.path.exists(import_folder_fullpath):
        os.mkdir(import_folder_fullpath)
    rm_dirs, move_ok = move_files_to_import_folder(album_data, import_folder_fullpath, failed_grab)
    if not move_ok:
        return
    cleanup_source_dirs(rm_dirs, import_folder_fullpath)
    logger.info(f"Attempting Lidarr import of {album_data['artist']} - {album_data['title']}")
    write_audio_tags(album_data)
    # Unmonitor before import so Lidarr won't re-queue it regardless of
    # whether the scan succeeds, fails, or partially imports.
    # beets (or manual intervention) can fix it from failed_imports/.
    try:
        album_lidarr_data = lidarr.get_album(album_data["album_id"])
        album_lidarr_data["monitored"] = False
        lidarr.upd_album(album_lidarr_data)
        logger.info(
            f"Unmonitored in Lidarr before import: "
            f"{album_data['artist']} - {album_data['title']}"
        )
    except Exception:
        logger.exception(
            f"Failed to unmonitor album before import: {album_data['title']}"
        )
    trigger_lidarr_import(album_data, failed_grab)


# ===========================================================================
# Download Monitoring
# ===========================================================================

def classify_album_state(album_entry):
    """
    Classifies the current download state of an album into one of three states:
    - "not_started": no file has any bytes transferred and none is InProgress.
      The album is queued locally or remotely. Defer to the next run.
    - "downloading": at least one InProgress file has averageSpeed above
      stalled_speed_threshold, or the stall poll counter hasn't been exceeded yet.
      Keep monitoring.
    - "stalled": all InProgress files have reported averageSpeed below
      stalled_speed_threshold for stalled_speed_polls consecutive poll cycles.
      Cancel and remove the album.
    The stall counter ("stall_polls") is stored directly on album_entry and
    incremented each poll cycle where no file is making sufficient progress.
    It is reset to zero as soon as any file is making progress.
    """
    files = album_entry["files"]
    # Determine whether any file has started at all
    any_started = any(
        f.get("status") and (
            f["status"].get("bytesTransferred", 0) > 0
            or "InProgress" in f["status"].get("state", "")
        )
        for f in files
    )
    if not any_started:
        return "not_started"
    # Check whether any InProgress file is making sufficient progress
    in_progress_files = [
        f for f in files
        if f.get("status") and "InProgress" in f["status"].get("state", "")
    ]
    if not in_progress_files:
        # All files are either done or in a terminal state — not stalled, let
        # the normal completion/error handlers deal with it
        return "downloading"
    making_progress = any(
        f["status"].get("averageSpeed", 0) >= stalled_speed_threshold
        for f in in_progress_files
    )
    if making_progress:
        album_entry["stall_polls"] = 0
        return "downloading"
    album_entry["stall_polls"] = album_entry.get("stall_polls", 0) + 1
    if album_entry["stall_polls"] >= stalled_speed_polls:
        return "stalled"
    logger.debug(
        f"Slow/stalled poll {album_entry['stall_polls']}/{stalled_speed_polls} "
        f"for: {album_entry['title']} - {album_entry['artist']}"
    )
    return "downloading"


def monitor_downloads(grab_list, failed_grab):
    save_grab_list(grab_list_file_path, grab_list)
    import_threads = []
    failed_grab_lock = threading.Lock()
    # Separate lock for grab list file writes to prevent concurrent corruption
    # from multiple threaded_import calls finishing simultaneously
    grab_list_save_lock = threading.Lock()

    def threaded_import(album_data):
        thread_failed = []
        process_completed_album(album_data, thread_failed)
        if thread_failed:
            with failed_grab_lock:
                failed_grab.extend(thread_failed)
        # Update persisted grab list now that this album is fully processed
        with grab_list_save_lock:
            save_grab_list(grab_list_file_path, grab_list)

    def delete_album(reason):
        cancel_and_delete(grab_list[album_id]["files"])
        logger.info(f"{reason} Album: {grab_list[album_id]['title']} Artist: {grab_list[album_id]['artist']}")
        del grab_list[album_id]
        try:
            failed_grab.append(lidarr.get_album(album_id))
        except Exception:
            logger.warning(
                f"Could not fetch album {album_id} from Lidarr (may have been deleted). "
                "Skipping failed_grab entry."
            )
        with grab_list_save_lock:
            save_grab_list(grab_list_file_path, grab_list)

    def handle_cancelled_or_aborted(file, problems):
        """
        Removes the cancelled/aborted file from tracking so it stops re-appearing
        each poll cycle. Deletes the whole album only if every file was cancelled.
        Returns True if the album was deleted and the outer loop should break.
        """
        if len(problems) == len(grab_list[album_id]["files"]):
            delete_album("Failed grab of")
            return True
        logger.info(f"Download cancelled/aborted, removing file from tracking: {file['filename']}")
        grab_list[album_id]["files"] = [
            f for f in grab_list[album_id]["files"] if f["filename"] != file["filename"]
        ]
        return False

    def handle_timed_out_or_errored(file, problems):
        """
        Retries the file up to 5 times before giving up.
        Returns True if the album was deleted and the outer loop should break.
        """
        if len(problems) == len(grab_list[album_id]["files"]):
            delete_album("Failed grab of")
            return True
        for download_file in grab_list[album_id]["files"]:
            if file["filename"] == download_file["filename"]:
                if "retry" not in download_file:
                    download_file["retry"] = 0
                download_file["retry"] += 1
                if download_file["retry"] < 5:
                    size = file["size"]
                    data_dict = [{"filename": file["filename"], "size": size}]
                    logger.info(
                        f"Download error (attempt {download_file['retry']}/5). Requeue file: {file['filename']}")
                    time.sleep(30)
                    requeue = slskd_do_enqueue(
                        file["username"],
                        data_dict,
                        file["file_dir"],
                    )
                    if requeue is not None:
                        download_file["id"] = requeue[0]["id"]
                        time.sleep(1)
                        _ = slskd_download_status(grab_list[album_id]["files"])
                    else:
                        delete_album("Failed grab of")
                        return True
                else:
                    delete_album("Failed grab of")
                    return True
        return False

    def handle_rejected(file, problems):
        """
        On any rejection, immediately increments the rejecting user's rejection count
        and blocks them if the threshold is reached. Then deletes the album so it will
        be re-searched on the next run and a different user can be tried.
        Returns True always — a rejection always ends monitoring of this album.
        """
        rejecting_user = file["username"]
        user_rejection_count[rejecting_user] = user_rejection_count.get(rejecting_user, 0) + 1
        logger.info(
            f"User {rejecting_user} rejected a download "
            f"({user_rejection_count[rejecting_user]}/{max_user_rejections}): {file['filename']}"
        )
        if user_rejection_count[rejecting_user] >= max_user_rejections:
            if rejecting_user not in ignored_users:
                ignored_users.append(rejecting_user)
                save_rejected_users(
                    rejected_users_path,
                    load_rejected_users(rejected_users_path) + [rejecting_user]
                )
                logger.warning(
                    f"User {rejecting_user} has been auto-added to ignored_users "
                    f"after {user_rejection_count[rejecting_user]} rejected download(s)"
                )
        delete_album("Rejected download, re-queuing for next search run:")
        return True

    while True:
        for album_id in list(grab_list.keys()):
            if not slskd_download_status(grab_list[album_id]["files"]):
                continue
            album_done, problems, queued = downloads_all_done(grab_list[album_id]["files"])
            state = classify_album_state(grab_list[album_id])
            if state == "not_started":
                logger.debug(
                    f"Album not yet started, deferring: "
                    f"{grab_list[album_id]['title']} - {grab_list[album_id]['artist']}"
                )
                continue
            if state == "stalled":
                delete_album("Stalled (no transfer progress) for")
                continue
            # state == "downloading": handle problems or completion normally
            if problems is not None:
                logger.debug(f"Download problems detected for album_id: {album_id}")
                for file in problems:
                    logger.debug(f"Checking {file['filename']}")
                    match file["status"]["state"]:
                        case ("Completed, Cancelled" | "Completed, Aborted"):
                            if handle_cancelled_or_aborted(file, problems):
                                break
                        case ("Completed, TimedOut" | "Completed, Errored"):
                            if handle_timed_out_or_errored(file, problems):
                                break
                        case "Completed, Rejected":
                            if handle_rejected(file, problems):
                                break
            else:
                if album_done:
                    album_data = grab_list[album_id]
                    album_data["album_id"] = album_id
                    logger.info(f"Completed download of Album: {album_data['title']} Artist: {album_data['artist']}")
                    t = threading.Thread(
                        target=threaded_import,
                        args=(album_data,),
                        daemon=True
                    )
                    t.start()
                    import_threads.append(t)
                    del grab_list[album_id]
        # Exit once no album is actively downloading.
        # not_started and stalled albums that survived are already persisted
        # to grab_list.json and will be resumed on the next run.
        active = [
            aid for aid in grab_list
            if classify_album_state(grab_list[aid]) == "downloading"
        ]
        if not active:
            if grab_list:
                logger.info(
                    f"{len(grab_list)} album(s) deferred (queued but not yet started) — "
                    "persisting for next run."
                )
                with grab_list_save_lock:
                    save_grab_list(grab_list_file_path, grab_list)
            break
        time.sleep(5)
    logger.info(f"All downloads complete. Waiting for {len(import_threads)} import(s) to finish...")
    for t in import_threads:
        t.join()
    logger.info("All imports complete.")
    if import_threads:
        try:
            slskd.transfers.remove_completed_downloads()
            logger.info("Removed completed downloads from SLSKD.")
        except Exception:
            logger.warning("Failed to remove completed downloads from SLSKD.", exc_info=True)


def grab_most_wanted(albums):
    """
    This is the "main loop" that calls all the functions to do all the work.
    Basic flow per item is as follows:
    Perform coarse search -> check search results for a match -> enqueue download.
    After that has happened for all downloads it shifts to monitoring:
    Monitor download, perform retries and/or requeues.
    When all completed, call Lidarr to import.
    """
    grab_list, failed_search, failed_grab = search_and_queue(albums)
    log_grab_summary(grab_list, failed_grab)
    logger.info(f"Waiting for downloads... monitor at: {''.join([slskd_host_url, slskd_url_base, 'downloads'])}")
    monitor_downloads(grab_list, failed_grab)
    failed_grab = deduplicate_failed_grab(failed_grab)
    log_failures(failed_search, failed_grab)
    all_failed = failed_search + failed_grab
    if enable_search_denylist:
        update_denylist_from_results(all_failed, grab_list)
    if remove_wanted_on_failure and len(all_failed) > 0:
        write_failure_list(all_failed)
        unmonitor_all_failed_in_lidarr(all_failed)
    return len(failed_search) + len(failed_grab)


def log_grab_summary(grab_list, failed_grab):
    """Logs the queued downloads and initial failed grabs after search_and_queue."""
    total_albums = len(grab_list)
    logger.info(f"Total downloads queued: {total_albums}")
    for album_id in grab_list:
        logger.info(f"Album: {grab_list[album_id]['title']} Artist: {grab_list[album_id]['artist']}")
    logger.info(f"Failed to find in search: {len(failed_grab)}")
    for album in failed_grab:
        logger.info(f"Album: {album['title']} Artist: {album['artist']['artistName']}")


def deduplicate_failed_grab(failed_grab):
    """Removes duplicate albums from failed_grab by album ID."""
    seen_ids = set()
    unique_failed_grab = []
    for album in failed_grab:
        if album["id"] not in seen_ids:
            seen_ids.add(album["id"])
            unique_failed_grab.append(album)
    if len(unique_failed_grab) != len(failed_grab):
        logger.info(f"Deduplicated failed_grab from {len(failed_grab)} to {len(unique_failed_grab)} entries")
    return unique_failed_grab


def log_failures(failed_search, failed_grab):
    """Logs all search and download failures."""
    for album in failed_search:
        logger.info(f"Search failed for Album: {album['title']} - Artist: {album['artist']['artistName']}")
    for album in failed_grab:
        logger.info(f"Download failed for Album: {album['title']} - Artist: {album['artist']['artistName']}")


def update_denylist_from_results(all_failed, grab_list):
    """Updates and saves the search denylist based on this run's successes and failures."""
    denylist = load_search_denylist(denylist_file_path)
    for album in all_failed:
        update_search_denylist(denylist, album["id"], False)
    for album_id in grab_list:
        update_search_denylist(denylist, album_id, True)
    save_search_denylist(denylist_file_path, denylist)


def write_failure_list(all_failed):
    """Writes a plain-text failure list to disk."""
    with open(failure_file_path, "w") as f:
        for album in all_failed:
            f.write(f"{album['artist']['artistName']} - {album['title']}\n")


def unmonitor_all_failed_in_lidarr(all_failed):
    """
    Unmonitors all failed albums in Lidarr.
    Acts as a safety net for download failures that slipped through earlier unmonitor calls.
    """
    for album in all_failed:
        try:
            album_data = lidarr.get_album(album["id"])
            album_data["monitored"] = False
            lidarr.upd_album(album_data)
            logger.info(f"Unmonitored in Lidarr: {album['artist']['artistName']} - {album['title']}")
        except Exception:
            logger.exception(f"Failed to unmonitor album in Lidarr: {album['title']}")


# ===========================================================================
# Lidarr Queue & Records
# ===========================================================================

def get_current_page(path: str, default_page=1) -> int:
    if os.path.exists(path):
        with open(path, "r") as file:
            page_string = file.read().strip()
            if page_string:
                return int(page_string)
            else:
                with open(path, "w") as file:
                    file.write(str(default_page))
                return default_page
    else:
        with open(path, "w") as file:
            file.write(str(default_page))
        return default_page


def update_current_page(path: str, page: str) -> None:
    with open(path, "w") as file:
        file.write(page)


def get_records(missing: bool) -> list:
    try:
        wanted = lidarr.get_wanted(
            page_size=page_size,
            sort_dir="ascending",
            sort_key="albums.title",
            missing=missing,
        )
    except (ConnectionError, requests.exceptions.ConnectionError) as ex:
        logger.error(f"An error occurred when attempting to get records: {ex}")
        return []
    total_wanted = wanted["totalRecords"]
    wanted_records = []
    if search_type == "all":
        page = 1
        while len(wanted_records) < total_wanted:
            try:
                wanted = lidarr.get_wanted(
                    page=page,
                    page_size=page_size,
                    sort_dir="ascending",
                    sort_key="albums.title",
                    missing=missing,
                )
            except ConnectionError as ex:
                logger.error(f"Failed to grab record: {ex}")
            wanted_records.extend(wanted["records"])
            page += 1
    elif search_type == "incrementing_page":
        page = get_current_page(current_page_file_path)
        try:
            wanted_records = lidarr.get_wanted(
                page=page,
                page_size=page_size,
                sort_dir="ascending",
                sort_key="albums.title",
                missing=missing,
            )["records"]
        except ConnectionError as ex:
            logger.error(f"Failed to grab record: {ex}")
        page = 1 if page >= math.ceil(total_wanted / page_size) else page + 1
        update_current_page(current_page_file_path, str(page))
    elif search_type == "first_page":
        wanted_records = wanted["records"]
    else:
        if os.path.exists(lock_file_path) and not is_docker():
            os.remove(lock_file_path)
        raise ValueError(f"[Search Settings] - {search_type = } is not valid")
    try:
        queued_records = lidarr.get_queue(sort_dir="ascending", sort_key="albums.title")
        total_queued = queued_records["totalRecords"]
        current_queue = queued_records["records"]
        if queued_records["pageSize"] < total_queued:
            page = 2
            while len(current_queue) < total_queued:
                try:
                    next_page = lidarr.get_queue(page=page, sort_key="albums.title", sort_dir="ascending")
                except ConnectionError as ex:
                    logger.error(f"Failed to get queue details: {ex}")
                    break
                current_queue.extend(next_page["records"])
                page += 1
        queued_album_ids = []
        for record in current_queue:
            if "albumId" in record:
                queued_album_ids.append(record["albumId"])
            else:
                logger.warning(f"Dropping entry due to missing key in keylist: [{record.keys()}]")
        wanted_records_not_queued = []
        for record in wanted_records:
            for release in record["releases"]:
                if release["albumId"] in queued_album_ids:
                    logger.info(f"Skipping record '{record['title']}' because it's already in download queue")
                    break
            else:
                wanted_records_not_queued.append(record)
        if len(wanted_records_not_queued) > 0:
            wanted_records = wanted_records_not_queued
        else:
            logger.info("No records wanted that aren't already queued")
            wanted_records = []
    except ConnectionError as ex:
        logger.error(f"Failed to get queue details so not filtering based on queue: {ex}")
    return wanted_records


# ===========================================================================
# Persistence (Denylist, Rejected Users, Folder Cache, Grab List)
# ===========================================================================

def load_search_denylist(file_path):
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r") as file:
            return json.load(file)
    except (json.JSONDecodeError, IOError) as ex:
        logger.warning(f"Error loading search denylist: {ex}. Starting with empty denylist.")
        return {}


def save_search_denylist(file_path, denylist):
    try:
        with open(file_path, "w") as file:
            json.dump(denylist, file, indent=2)
    except IOError as ex:
        logger.error(f"Error saving search denylist: {ex}")


def is_search_denylisted(denylist, album_id, max_failures):
    album_key = str(album_id)
    if album_key in denylist:
        return denylist[album_key]["failures"] >= max_failures
    return False


def update_search_denylist(denylist, album_id, success):
    album_key = str(album_id)
    current_datetime = datetime.now()
    current_datetime_str = current_datetime.strftime("%Y-%m-%dT%H:%M:%S")
    if success:
        if album_key in denylist:
            logger.info("Removing album from denylist: %s", denylist[album_key]["album_id"])
            del denylist[album_key]
    else:
        if album_key in denylist:
            denylist[album_key]["failures"] += 1
            denylist[album_key]["last_attempt"] = current_datetime_str
            logger.info(f"Incremented denylist failures for album {album_key} (now {denylist[album_key]['failures']})")
        else:
            logger.info(f"Adding album to denylist: {album_key}")
            denylist[album_key] = {
                "failures": 1,
                "last_attempt": current_datetime_str,
                "album_id": album_id,
            }


def load_rejected_users(file_path):
    if not os.path.exists(file_path):
        return []
    try:
        with open(file_path, "r") as f:
            return [line.strip() for line in f if line.strip()]
    except IOError as ex:
        logger.warning(f"Error loading rejected users: {ex}")
        return []


def save_rejected_users(file_path, users):
    try:
        with open(file_path, "w") as f:
            for user in users:
                f.write(f"{user}\n")
    except IOError as ex:
        logger.error(f"Error saving rejected users: {ex}")


def load_folder_cache(file_path, ttl_hours=24):
    """
    Loads the persisted folder cache from disk, discarding any entries
    older than ttl_hours to prevent stale peer directory data building up.
    """
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, IOError) as ex:
        logger.warning(f"Error loading folder cache: {ex}. Starting with empty cache.")
        return {}
    cutoff = datetime.now().timestamp() - (ttl_hours * 3600)
    cleaned = {}
    expired = 0
    for username, folders in raw.items():
        valid_folders = {
            folder: data for folder, data in folders.items()
            if data.get("cached_at", 0) >= cutoff
        }
        if valid_folders:
            cleaned[username] = valid_folders
        else:
            expired += 1
    if expired:
        logger.info(f"Folder cache: expired {expired} user entr(ies) older than {ttl_hours}h")
    logger.info(f"Loaded folder cache with {len(cleaned)} user entr(ies)")
    return cleaned


def save_folder_cache(file_path, cache):
    """
    Saves the folder cache to disk, injecting a cached_at timestamp
    into each entry so TTL can be enforced on the next load.
    """
    try:
        stamped = {}
        now = datetime.now().timestamp()
        for username, folders in cache.items():
            stamped[username] = {}
            for folder, data in folders.items():
                entry = dict(data)
                entry["cached_at"] = now
                stamped[username][folder] = entry
        with open(file_path, "w") as f:
            json.dump(stamped, f, indent=2)
        logger.info(f"Saved folder cache with {len(stamped)} user entr(ies)")
    except IOError as ex:
        logger.error(f"Error saving folder cache: {ex}")


def save_grab_list(file_path, grab_list):
    try:
        with open(file_path, "w") as f:
            json.dump(grab_list, f, indent=2)
    except IOError as ex:
        logger.error(f"Error saving grab list: {ex}")


def load_grab_list(file_path):
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r") as f:
            raw = json.load(f)
        # JSON keys are always strings; coerce album IDs back to int to match
        # what the Lidarr API and the rest of the code expect
        return {int(k): v for k, v in raw.items()}
    except (json.JSONDecodeError, IOError, ValueError) as ex:
        logger.warning(f"Error loading grab list: {ex}. Starting with empty grab list.")
        return {}


# ===========================================================================
# Utilities
# ===========================================================================

def is_docker():
    return os.getenv("IN_DOCKER") is not None


def slskd_version_check(version, target="0.22.2"):
    version_tuple = tuple(map(int, version.split(".")[:3]))
    target_tuple = tuple(map(int, target.split(".")[:3]))
    return version_tuple > target_tuple


def setup_logging(config):
    if "Logging" in config:
        valid_keys = {"level", "format", "datefmt", "filename", "filemode"}
        log_config = {k: v for k, v in config["Logging"].items() if k in valid_keys}
    else:
        log_config = DEFAULT_LOGGING_CONF
    logging.basicConfig(**log_config)


# ===========================================================================
# Startup: Argument Parsing, Config & Settings Loading
# ===========================================================================

def parse_args():
    """Parse and return command-line arguments."""
    parser = argparse.ArgumentParser(
        description="""Soularr reads all of your "wanted" albums/artists from Lidarr and downloads them using Slskd"""
    )
    default_data_directory = os.getcwd()
    if is_docker():
        default_data_directory = "/data"
    parser.add_argument(
        "-c", "--config-dir",
        default=default_data_directory,
        const=default_data_directory,
        nargs="?",
        type=str,
        help="Config directory (default: %(default)s)",
    )
    parser.add_argument(
        "-v", "--var-dir",
        default=default_data_directory,
        const=default_data_directory,
        nargs="?",
        type=str,
        help="Var directory (default: %(default)s)",
    )
    parser.add_argument(
        "--no-lock-file",
        action="store_false",
        dest="lock_file",
        default=True,
        help="Disable lock file creation",
    )
    return parser.parse_args()


def setup_file_paths(args):
    """Set all global file path variables derived from the parsed args."""
    global lock_file_path, config_file_path, failure_file_path, current_page_file_path
    global denylist_file_path, rejected_users_path, folder_cache_path, grab_list_file_path
    lock_file_path = os.path.join(args.var_dir, ".soularr.lock")
    config_file_path = os.path.join(args.config_dir, "config.ini")
    failure_file_path = os.path.join(args.var_dir, "failure_list.txt")
    current_page_file_path = os.path.join(args.var_dir, ".current_page.txt")
    denylist_file_path = os.path.join(args.var_dir, "search_denylist.json")
    rejected_users_path = os.path.join(args.var_dir, "rejected_users.txt")
    folder_cache_path = os.path.join(args.var_dir, "folder_cache.json")
    grab_list_file_path = os.path.join(args.var_dir, "grab_list.json")


def load_and_validate_config():
    """
    Reads config.ini from disk. Logs a helpful error and exits if the file is missing.
    Returns the populated ConfigParser object on success.
    """
    cfg = configparser.ConfigParser(interpolation=EnvInterpolation())
    if os.path.exists(config_file_path):
        cfg.read(config_file_path)
        return cfg
    if is_docker():
        logger.error(
            'Config file does not exist! Please mount "/data" and place your "config.ini" file there. '
            'Alternatively, pass `--config-dir /directory/of/your/liking` as post arguments to store the config somewhere else.'
        )
    else:
        logger.error(
            "Config file does not exist! Please place it in the working directory. "
            "Alternatively, pass `--config-dir /directory/of/your/liking` as post arguments to store the config somewhere else."
        )
    logger.error("See: https://github.com/mrusse/soularr/blob/main/config.ini for an example config file.")
    if os.path.exists(lock_file_path) and not is_docker():
        os.remove(lock_file_path)
    sys.exit(0)


def load_settings(cfg):
    """Read all user-facing settings from the config into global variables."""
    global slskd_api_key, lidarr_api_key, lidarr_download_dir, slskd_download_dir
    global lidarr_host_url, slskd_host_url, stalled_speed_threshold, stalled_speed_polls
    global delete_searches, slskd_url_base, ignored_users, max_user_rejections
    global search_blacklist, search_type, search_source, download_filtering
    global use_extension_whitelist, extensions_whitelist, search_sources
    global minimum_match_ratio, page_size, remove_wanted_on_failure
    global enable_search_denylist, max_search_failures, use_most_common_tracknum
    global allow_multi_disc, accepted_countries, skip_region_check
    global accepted_formats, allowed_filetypes, config

    config = cfg

    slskd_api_key = cfg["Slskd"]["api_key"]
    lidarr_api_key = cfg["Lidarr"]["api_key"]
    lidarr_download_dir = cfg["Lidarr"]["download_dir"]
    slskd_download_dir = cfg["Slskd"]["download_dir"]
    lidarr_host_url = cfg["Lidarr"]["host_url"]
    slskd_host_url = cfg["Slskd"]["host_url"]
    # Minimum averageSpeed (bytes/sec) a file must maintain to not count as stalled.
    # Default: 100 bytes/sec — anything slower counts as no progress.
    stalled_speed_threshold = cfg.getint("Slskd", "stalled_speed_threshold", fallback=100)
    # Number of consecutive poll cycles all InProgress files must be below
    # stalled_speed_threshold before the album is declared stalled and cancelled.
    # At the 5-second poll interval, the default of 12 means ~60 seconds of no progress.
    stalled_speed_polls = cfg.getint("Slskd", "stalled_speed_polls", fallback=12)
    delete_searches = cfg.getboolean("Slskd", "delete_searches", fallback=True)
    slskd_url_base = cfg.get("Slskd", "url_base", fallback="/")

    raw_ignored = cfg.get("Search Settings", "ignored_users", fallback="").split(",")
    persisted_rejected = load_rejected_users(rejected_users_path)
    ignored_users = [u for u in list(set(raw_ignored + persisted_rejected)) if u]
    if persisted_rejected:
        logger.info(f"Loaded {len(persisted_rejected)} previously rejected user(s): {persisted_rejected}")

    max_user_rejections = cfg.getint("Search Settings", "max_user_rejections", fallback=3)
    search_blacklist = [w.strip() for w in cfg.get("Search Settings", "search_blacklist", fallback="").split(",") if w.strip()]
    search_type = cfg.get("Search Settings", "search_type", fallback="first_page").lower().strip()
    search_source = cfg.get("Search Settings", "search_source", fallback="missing").lower().strip()
    download_filtering = cfg.getboolean("Download Settings", "download_filtering", fallback=False)
    use_extension_whitelist = cfg.getboolean("Download Settings", "use_extension_whitelist", fallback=False)
    extensions_whitelist = [e.strip() for e in cfg.get("Download Settings", "extensions_whitelist", fallback="txt,jpg").split(",") if e.strip()]
    search_sources = [search_source] if search_source != "all" else ["missing", "cutoff_unmet"]
    minimum_match_ratio = cfg.getfloat("Search Settings", "minimum_filename_match_ratio", fallback=0.5)
    page_size = cfg.getint("Search Settings", "number_of_albums_to_grab", fallback=10)
    remove_wanted_on_failure = cfg.getboolean("Search Settings", "remove_wanted_on_failure", fallback=True)
    enable_search_denylist = cfg.getboolean("Search Settings", "enable_search_denylist", fallback=False)
    max_search_failures = cfg.getint("Search Settings", "max_search_failures", fallback=3)
    use_most_common_tracknum = cfg.getboolean("Release Settings", "use_most_common_tracknum", fallback=True)
    allow_multi_disc = cfg.getboolean("Release Settings", "allow_multi_disc", fallback=True)

    default_accepted_countries = "Europe,Japan,United Kingdom,United States,[Worldwide],Australia,Canada"
    default_accepted_formats = "CD,Digital Media,Vinyl"
    accepted_countries = cfg.get("Release Settings", "accepted_countries", fallback=default_accepted_countries).split(",")
    skip_region_check = cfg.getboolean("Release Settings", "skip_region_check", fallback=False)
    accepted_formats = cfg.get("Release Settings", "accepted_formats", fallback=default_accepted_formats).split(",")

    raw_filetypes = cfg.get("Search Settings", "allowed_filetypes", fallback="flac,mp3")
    allowed_filetypes = [f.strip() for f in raw_filetypes.split(",") if f.strip()]


def initialize_runtime_state(cfg):
    """Reset in-memory caches and load the persisted folder cache."""
    global search_cache, broken_user, user_load, user_rejection_count, folder_cache
    search_cache = {}
    broken_user = []
    user_load = {}
    user_rejection_count = {}
    folder_cache = load_folder_cache(
        folder_cache_path,
        ttl_hours=cfg.getint("Slskd", "folder_cache_ttl_hours", fallback=24)
    )


def initialize_api_clients():
    """Instantiate and assign the global Lidarr and SLSKD API client objects."""
    global slskd, lidarr
    slskd = slskd_api.SlskdClient(host=slskd_host_url, api_key=slskd_api_key, url_base=slskd_url_base)
    lidarr = LidarrAPI(lidarr_host_url, lidarr_api_key)


def resume_in_progress_downloads():
    """
    If a grab_list was persisted from a previous run, resume monitoring those
    downloads before starting a new search cycle.
    """
    persisted_grab_list = load_grab_list(grab_list_file_path)
    if not persisted_grab_list:
        return
    logger.info(f"Resuming {len(persisted_grab_list)} in-progress download(s) from previous run")
    resume_failed = []
    monitor_downloads(persisted_grab_list, resume_failed)
    if os.path.exists(grab_list_file_path):
        os.remove(grab_list_file_path)
    if remove_wanted_on_failure and resume_failed:
        for album in resume_failed:
            try:
                album_data = lidarr.get_album(album["id"])
                album_data["monitored"] = False
                lidarr.upd_album(album_data)
                logger.info(f"Unmonitored resumed failure in Lidarr: {album['artist']['artistName']} - {album['title']}")
            except Exception:
                logger.exception(f"Failed to unmonitor resumed album: {album['title']}")


def collect_wanted_records():
    """Fetch all wanted records from every configured search source and return them."""
    wanted_records = []
    for source in search_sources:
        logger.debug(f"Getting records from {source}")
        missing = source == "missing"
        wanted_records.extend(get_records(missing))
    return wanted_records


def run_grab_cycle(wanted_records):
    """Filter the wanted list then run the full search-download-import cycle."""
    filtered = filter_list(wanted_records)
    if filtered is None:
        logger.info("No releases wanted that aren't on the deny list and/or blacklisted")
        return 0
    return grab_most_wanted(filtered)


def report_final_results(failed_count):
    """Log the final outcome message after a grab cycle completes."""
    if failed_count == 0:
        logger.info("Soularr finished. Exiting...")
    elif remove_wanted_on_failure:
        logger.info(
            f'{failed_count}: releases failed to find a match in the search results. '
            f'View "failure_list.txt" for list of failed albums.'
        )
    else:
        logger.info(f"{failed_count}: releases failed to find a match in the search results and are still wanted.")


# ===========================================================================
# Entry Point
# ===========================================================================

def main():
    folder_cache_loaded = False

    args = parse_args()
    setup_file_paths(args)

    if not is_docker() and os.path.exists(lock_file_path) and args.lock_file:
        logger.info("Soularr instance is already running.")
        sys.exit(1)

    try:
        if not is_docker() and args.lock_file:
            with open(lock_file_path, "w") as lock_file:
                lock_file.write("locked")

        cfg = load_and_validate_config()
        load_settings(cfg)
        setup_logging(cfg)
        initialize_runtime_state(cfg)
        folder_cache_loaded = True
        initialize_api_clients()

        resume_in_progress_downloads()

        try:
            wanted_records = collect_wanted_records()
        except ValueError as ex:
            logger.error(f"An error occurred: {ex}")
            logger.error("Exiting...")
            sys.exit(0)

        if len(wanted_records) > 0:
            try:
                failed_count = run_grab_cycle(wanted_records)
            except Exception:
                logger.exception("Fatal error! Exiting...")
                if os.path.exists(lock_file_path) and not is_docker():
                    os.remove(lock_file_path)
                sys.exit(0)
            report_final_results(failed_count)
        else:
            logger.info("No releases wanted. Exiting...")

    finally:
        if folder_cache_loaded:
            save_folder_cache(folder_cache_path, folder_cache)
        if os.path.exists(lock_file_path) and not is_docker():
            os.remove(lock_file_path)


if __name__ == "__main__":
    main()
