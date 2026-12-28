#!/usr/bin/env python3
"""
jellyfin_cleanup.py

Deletes watched TV episodes from a Jellyfin library that are older than X days since being watched.

Usage:
    python3 jellyfin_cleanup.py --url <JELLYFIN_URL> --apikey <API_KEY> --days <DAYS_OLD> [--dry-run]

Arguments:
    --url      Jellyfin server URL (e.g., http://localhost:8096)
    --apikey   Jellyfin API key
    --days     Number of days after which watched episodes are deleted
    --dry-run  Only print what would be deleted, do not actually delete

Requires: requests
"""
import argparse
import logging
import os
import requests
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("jellyfin_cleanup")


def setup_logging(log_file=None, verbose=False):
    level = logging.DEBUG if verbose else logging.INFO
    handlers = [logging.StreamHandler()]
    if log_file:
        log_dir = os.path.dirname(log_file)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def auth_headers(api_key):
    return {"Authorization": f'MediaBrowser Token="{api_key}"'}


def get_users(jellyfin_url, api_key):
    resp = requests.get(f"{jellyfin_url}/Users", headers=auth_headers(api_key))
    resp.raise_for_status()
    return resp.json()


def get_libraries(jellyfin_url, api_key):
    # Try the most common endpoint first
    url1 = f"{jellyfin_url}/Library/MediaFolders"
    url2 = f"{jellyfin_url}/Library/SelectableMediaFolders"
    headers = auth_headers(api_key)
    errors = []
    for url in [url1, url2]:
        resp = requests.get(url, headers=headers)
        if resp.status_code == 200:
            data = resp.json()
            # /Library/MediaFolders returns {"Items": [...]}, /SelectableMediaFolders may return a list
            if isinstance(data, dict) and "Items" in data:
                return data["Items"]
            return data
        errors.append(f"{url} ({resp.status_code})")
    raise Exception(f"Could not retrieve libraries. Tried: {', '.join(errors)}")


def get_episodes_for_user(jellyfin_url, api_key, user_id):
    params = {
        "IncludeItemTypes": "Episode",
        "Recursive": "true",
        "Fields": "Path,DatePlayed,SeriesName,SeasonName,Name,ParentId,SeriesId,AncestorIds,ParentIndexNumber,IndexNumber,RunTimeTicks"
    }
    resp = requests.get(f"{jellyfin_url}/Users/{user_id}/Items", params=params, headers=auth_headers(api_key))
    resp.raise_for_status()
    return resp.json().get("Items", [])


def get_watched_percent(ep):
    user_data = ep.get("UserData", {})
    pct = user_data.get("PlayedPercentage")
    if pct is not None:
        return float(pct)
    pos = user_data.get("PlaybackPositionTicks", 0) or 0
    runtime = ep.get("RunTimeTicks", 0) or 0
    if runtime > 0 and pos > 0:
        return (pos / runtime) * 100.0
    if user_data.get("Played"):
        return 100.0
    return 0.0


def get_library_episodes(jellyfin_url, api_key, library_id):
    params = {
        "ParentId": library_id,
        "Recursive": "true",
        "IncludeItemTypes": "Episode",
        "Fields": "Path,SeriesName,SeasonName,Name,ParentId,SeriesId,ParentIndexNumber,IndexNumber"
    }
    resp = requests.get(f"{jellyfin_url}/Items", params=params, headers=auth_headers(api_key))
    resp.raise_for_status()
    return resp.json().get("Items", [])


def delete_episode(jellyfin_url, api_key, item_id):
    resp = requests.delete(f"{jellyfin_url}/Items/{item_id}", headers=auth_headers(api_key))
    resp.raise_for_status()
    return resp.status_code == 204


def main():
    parser = argparse.ArgumentParser(description="Delete watched Jellyfin TV episodes older than X days.")
    parser.add_argument("--url", required=True, help="Jellyfin server URL")
    parser.add_argument("--apikey", required=True, help="Jellyfin API key")
    parser.add_argument("--days", type=int, required=True, help="Days after which to delete watched episodes")
    parser.add_argument("--library", required=True, help="Name or ID of the target library (collection)")
    parser.add_argument("--dry-run", action="store_true", help="Only print what would be deleted")
    parser.add_argument("--match-substring", help="Substring to match in episode path (fallback for library issues)")
    parser.add_argument("--buffer", help="Number of episodes to keep from last to delete")
    parser.add_argument(
        "--min-watched-percent",
        type=float,
        default=90.0,
        help="Minimum watched percentage to treat an episode as watched (default: 90)",
    )
    parser.add_argument(
        "--unsafe-predict-delete",
        action="store_true",
        help="Also delete earlier episodes in the same series when a later episode is watched and qualifies for deletion",
    )
    parser.add_argument(
        "--log-file",
        help="Path to write logs to (defaults to ./logs/delete.log on non-dry runs)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    log_file = args.log_file
    if not log_file and not args.dry_run:
        log_file = os.path.join(".", "logs", "delete.log")

    setup_logging(log_file=log_file, verbose=args.verbose)
    logger.info(
        "Starting cleanup: library='%s', days=%d, min_watched_percent=%.1f%%, dry_run=%s, unsafe_predict_delete=%s",
        args.library,
        args.days,
        args.min_watched_percent,
        args.dry_run,
        args.unsafe_predict_delete,
    )

    # Find the library ID and path
    libraries = get_libraries(args.url, args.apikey)
    library_id = None
    library_path = None
    for lib in libraries:
        if args.library.lower() == lib.get("Name", "").lower() or args.library == lib.get("Id"):
            library_id = lib["Id"]
            # Try to get the path (Jellyfin: "Path" or "Locations")
            library_path = lib.get("Path")
            if not library_path:
                # Some Jellyfin versions use "Locations" as a list
                locs = lib.get("Locations")
                if isinstance(locs, list) and locs:
                    library_path = locs[0]
            break
    if not library_id or not library_path:
        logger.error("Library '%s' not found or has no path. Available libraries:", args.library)
        for lib in libraries:
            name = lib.get('Name')
            lid = lib.get('Id')
            path = lib.get('Path') or (lib.get('Locations')[0] if isinstance(lib.get('Locations'), list) and lib.get('Locations') else None)
            logger.info("  %s (ID: %s) Path: %s", name, lid, path)
        return

    if args.days == 0:
        cutoff = None  # Match all watched episodes
    else:
        cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
    # Fetch all series/parent IDs in the selected library
    def get_library_item_ids(jellyfin_url, api_key, library_id):
        # Recursively fetch all Series, Season, and Episode IDs in the library
        ids = set()
        params = {
            "ParentId": library_id,
            "Recursive": "true",
            "IncludeItemTypes": "Series,Season,Episode",
            "Fields": "Id"
        }
        resp = requests.get(f"{jellyfin_url}/Items", params=params, headers=auth_headers(api_key))
        resp.raise_for_status()
        for item in resp.json().get("Items", []):
            if "Id" in item:
                ids.add(item["Id"])
        return ids

    library_item_ids = get_library_item_ids(args.url, args.apikey, library_id)
    logger.debug("Library ID: %s", library_id)
    logger.debug("Library item IDs: %s ... total %d IDs", list(library_item_ids)[:10], len(library_item_ids))

    library_episodes = get_library_episodes(args.url, args.apikey, library_id) if args.unsafe_predict_delete else []
    deleted_ids = set()

    users = get_users(args.url, args.apikey)
    for user in users:
        user_id = user["Id"]
        logger.info("Checking episodes for user: %s", user["Name"])
        episodes = get_episodes_for_user(args.url, args.apikey, user_id)
        matched = 0
        deleted_count = 0
        max_watched_by_series = {}
        for ep in episodes:
            watched_pct = get_watched_percent(ep)
            if watched_pct < args.min_watched_percent:
                continue
            ep_path = ep.get("Path")
            parent_id = ep.get("ParentId")
            series_id = ep.get("SeriesId")
            logger.debug("Library path: %s", library_path)
            logger.debug("Episode path: %s", ep_path)
            logger.debug("ParentId: %s | SeriesId: %s | LibraryId: %s", parent_id, series_id, library_id)
            logger.debug("Watched: %.1f%% (min: %.1f%%)", watched_pct, args.min_watched_percent)
            # Fallback: match by substring in path if provided
            if args.match_substring:
                if not ep_path or args.match_substring not in ep_path:
                    logger.debug("Skipped: path does not contain substring '%s'.", args.match_substring)
                    continue
            else:
                # Also match if ParentId or SeriesId matches the library_id directly or in library_item_ids
                if not (
                    parent_id in library_item_ids or
                    series_id in library_item_ids or
                    parent_id == library_id or
                    series_id == library_id
                ):
                    logger.debug("Skipped: ParentId/SeriesId not in library or not matching library_id.")
                    continue
            # Use DatePlayed, or fallback to UserData.LastPlayedDate
            date_played = ep.get("DatePlayed")
            if not date_played:
                user_data = ep.get("UserData", {})
                date_played = user_data.get("LastPlayedDate")
            qualifies = False
            dt_played = None
            if cutoff is None:
                qualifies = True
            elif date_played:
                # DatePlayed is in ISO format
                dt_played = datetime.strptime(date_played[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                qualifies = dt_played < cutoff
                if not qualifies:
                    logger.debug("Skipped (too recent): %s watched %s (cutoff %s)", ep_path, dt_played, cutoff)
            else:
                logger.debug("Skipped (no LastPlayedDate/DatePlayed): %s", ep_path)
            if not qualifies:
                continue

            matched += 1
            season_num = ep.get("ParentIndexNumber")
            ep_num = ep.get("IndexNumber")
            if args.unsafe_predict_delete and series_id and season_num and season_num > 0 and ep_num is not None:
                key = (season_num, ep_num)
                if series_id not in max_watched_by_series or key > max_watched_by_series[series_id]:
                    max_watched_by_series[series_id] = key

            if ep["Id"] not in deleted_ids:
                path = ep_path
                desc = f"{ep.get('SeriesName', '?')} - {ep.get('SeasonName', '?')} - {ep.get('Name', '?')}"
                if dt_played is not None:
                    logger.info("Would delete: %s | Path: %s | Watched: %s (%.1f%%)", desc, path, dt_played, watched_pct)
                else:
                    logger.info("Would delete: %s | Path: %s | Watched: %.1f%%", desc, path, watched_pct)
                if not args.dry_run:
                    try:
                        delete_episode(args.url, args.apikey, ep["Id"])
                        deleted_ids.add(ep["Id"])
                        deleted_count += 1
                        logger.info("Deleted: %s", desc)
                    except Exception as e:
                        logger.error("Failed to delete %s: %s", desc, e)
                else:
                    deleted_ids.add(ep["Id"])

        if args.unsafe_predict_delete and max_watched_by_series:
            for ep in library_episodes:
                ep_id = ep.get("Id")
                if not ep_id or ep_id in deleted_ids:
                    continue
                series_id = ep.get("SeriesId")
                if series_id not in max_watched_by_series:
                    continue
                ep_path = ep.get("Path")
                if args.match_substring and (not ep_path or args.match_substring not in ep_path):
                    continue
                season_num = ep.get("ParentIndexNumber")
                ep_num = ep.get("IndexNumber")
                # Skip specials (season 0) and unnumbered episodes
                if not season_num or season_num <= 0 or ep_num is None:
                    continue
                trigger = max_watched_by_series[series_id]
                if (season_num, ep_num) < trigger:
                    matched += 1
                    desc = f"{ep.get('SeriesName', '?')} - {ep.get('SeasonName', '?')} - {ep.get('Name', '?')}"
                    logger.info(
                        "Would delete (predicted from S%02dE%02d): %s | Path: %s",
                        trigger[0],
                        trigger[1],
                        desc,
                        ep_path,
                    )
                    if not args.dry_run:
                        try:
                            delete_episode(args.url, args.apikey, ep_id)
                            deleted_ids.add(ep_id)
                            deleted_count += 1
                            logger.info("Deleted: %s", desc)
                        except Exception as e:
                            logger.error("Failed to delete %s: %s", desc, e)
                    else:
                        deleted_ids.add(ep_id)

        if matched == 0:
            logger.info("No episodes matched criteria for deletion for user: %s", user["Name"])
        else:
            logger.info("User %s summary: matched=%d, deleted=%d", user["Name"], matched, deleted_count)

if __name__ == "__main__":
    main()
