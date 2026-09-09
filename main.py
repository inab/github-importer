import os
import json
import time
import random
import logging
import argparse
from pathlib import Path
from datetime import datetime, timedelta

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

from utils import connect_db, push_entry, add_metadata_to_entry


DEFAULT_CACHE_FILE = "github_import_cache.json"
DEFAULT_LISTING_CACHE_FILE = "repos_to_import.json"
DEFAULT_RUN_LOG_FILE = "import_run.jsonl"
DEFAULT_DELAY = 1.5
DEFAULT_MAX_RETRIES = 1
DEFAULT_TIMEOUT = 60
# PRETOOLS provenance field, unprefixed and stored as an ISO-8601 string.
PRETOOLS_UPDATED_FIELD = "last_updated_at"


def utc_now():
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def normalize_repo_url(repo_url: str) -> str:
    repo_url = repo_url.strip()
    if repo_url.endswith(".git"):
        repo_url = repo_url[:-4]
    if repo_url.endswith("/"):
        repo_url = repo_url[:-1]
    return repo_url


def repo_owner(repo_url: str):
    repo_url = normalize_repo_url(repo_url)
    owner, repo = repo_url.split("/")[-2:]
    return owner, repo


def resolve_repo_argument(repo_ref: str) -> str:
    """Turn a user-provided repository reference into a full GitHub URL.

    Accepts a full URL (http/https, with or without a trailing .git or slash)
    or an "owner/repo" shorthand.
    """
    ref = normalize_repo_url(repo_ref)

    if "://" not in ref:
        ref = "https://" + (ref if ref.startswith("github.com/") else "github.com/" + ref.lstrip("/"))

    parts = [p for p in ref.split("://", 1)[1].split("/") if p]
    if len(parts) < 3:
        raise ValueError(
            f"Could not read an owner and repository from '{repo_ref}'. "
            f"Use https://github.com/OWNER/REPO or OWNER/REPO."
        )

    return ref


def append_jsonl(log_path: Path, record: dict) -> None:
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def atomic_json_dump(data: dict, path: Path) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    tmp_path.replace(path)


def atomic_json_dump_list(data: list, path: Path) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    tmp_path.replace(path)


def load_json_file(path: Path, default):
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        logging.warning(f"Could not read {path}. Using default value.")
        return default


def get_pretools_repositories(pretools_collection, updated_since: str = None):
    """List the GitHub repository URLs referenced by PRETOOLS entries.

    `updated_since` is an ISO-8601 string. PRETOOLS stores its provenance field
    unprefixed and as a *string* (`last_updated_at`, e.g. "2026-09-04T11:32:54.828140",
    local naive time), so the cutoff has to be a string too: MongoDB orders String
    before Date across types, and comparing against a datetime would match nothing.
    """
    pipeline = []
    if updated_since:
        pipeline.append({"$match": {PRETOOLS_UPDATED_FIELD: {"$gte": updated_since}}})
    pipeline += [
        {"$unwind": "$data.repository"},
        {"$match": {"data.repository.kind": "github"}},
        {"$project": {"_id": 0, "url": "$data.repository.url"}},
    ]
    results = pretools_collection.aggregate(pipeline)

    repositories = set()
    for result in results:
        url = result.get("url")
        if url:
            repositories.add(normalize_repo_url(url))

    if updated_since and not repositories:
        logging.warning(
            f"No PRETOOLS entry has '{PRETOOLS_UPDATED_FIELD}' >= {updated_since}. "
            f"Either nothing changed upstream, or this collection does not use that "
            f"field (it must be an ISO-8601 string, not a date)."
        )

    return sorted(repositories)


def windowed_listing_path(base: Path, days: int) -> Path:
    """Listing cache path for a recency window: repos_to_import.updated-10d.json."""
    return base.with_name(f"{base.stem}.updated-{days}d{base.suffix}")


def describe_file_age(path: Path) -> str:
    try:
        age_days = (time.time() - path.stat().st_mtime) / 86400
    except OSError:
        return "unknown age"
    return f"{age_days:.1f} days ago"


def load_or_build_listing_cache(
    pretools_collection,
    listing_cache_path: Path,
    force_refresh: bool,
    updated_since: str = None,
):
    if listing_cache_path.exists() and not force_refresh:
        repos = load_json_file(listing_cache_path, default=[])
        repos = [normalize_repo_url(r) for r in repos]
        repos = sorted(set(repos))
        if updated_since:
            # A windowed listing goes stale as the window slides, so say how old it is.
            logging.info(
                f"Reusing windowed listing built {describe_file_age(listing_cache_path)} "
                f"({len(repos)} repos): {listing_cache_path}. "
                f"Pass --refresh-listing-cache to rebuild."
            )
        else:
            logging.info(f"Loaded {len(repos)} repositories from listing cache: {listing_cache_path}")
        return repos

    repos = get_pretools_repositories(pretools_collection, updated_since=updated_since)
    atomic_json_dump_list(repos, listing_cache_path)
    logging.info(f"Built listing cache with {len(repos)} repositories: {listing_cache_path}")
    return repos


def build_session(max_retries: int) -> requests.Session:
    retry = Retry(
        total=max_retries,
        read=max_retries,
        connect=max_retries,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET", "POST"]),
        raise_on_status=False,
    )

    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def load_cache(cache_path: Path) -> dict:
    default = {
        "completed": {},
        "failed": {},
        "stats": {
            "processed": 0,
            "success": 0,
            "failed": 0,
            "last_update": None,
        },
    }
    cache = load_json_file(cache_path, default)
    if "completed" not in cache:
        cache["completed"] = {}
    if "failed" not in cache:
        cache["failed"] = {}
    if "stats" not in cache:
        cache["stats"] = default["stats"]
    return cache


def save_cache(cache: dict, cache_path: Path) -> None:
    cache["stats"]["last_update"] = utc_now()
    atomic_json_dump(cache, cache_path)


def mark_completed(cache: dict, repo_url: str, identifier: str) -> None:
    cache["completed"][repo_url] = {
        "identifier": identifier,
        "timestamp": utc_now(),
    }
    cache["failed"].pop(repo_url, None)
    cache["stats"]["processed"] += 1
    cache["stats"]["success"] += 1


def mark_failed(cache: dict, repo_url: str, error: str) -> None:
    previous = cache["failed"].get(repo_url, {})
    attempts = previous.get("attempts", 0) + 1
    cache["failed"][repo_url] = {
        "error": error,
        "timestamp": utc_now(),
        "attempts": attempts,
    }
    cache["stats"]["processed"] += 1
    cache["stats"]["failed"] += 1


def get_rate_limit(session: requests.Session, token: str):
    rate_limit_url = "https://api.github.com/rate_limit"
    headers = {
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "Accept": "application/vnd.github+json",
    }
    try:
        response = session.get(rate_limit_url, headers=headers, timeout=DEFAULT_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        remaining = data["resources"]["core"]["remaining"]
        reset_time = data["resources"]["core"]["reset"]
        return remaining, reset_time
    except Exception as e:
        logging.warning(f"Could not retrieve GitHub rate limit: {e}")
        return None, None


def wait_for_rate_limit_reset(reset_time: int, extra_seconds: int = 5):
    current_time = time.time()
    wait_seconds = reset_time - current_time
    if wait_seconds > 0:
        sleep_for = wait_seconds + extra_seconds
        logging.warning(f"Rate limit reached. Sleeping for {sleep_for:.1f}s")
        time.sleep(sleep_for)


def polite_delay(base_delay: float):
    jitter = random.uniform(0.2, 1.0)
    time.sleep(base_delay + jitter)


def get_repository_info(
    repo_url: str,
    token: str,
    session: requests.Session,
    base_delay: float = DEFAULT_DELAY,
    max_attempts: int = DEFAULT_MAX_RETRIES,
):
    request_url = "https://observatory.openebench.bsc.es/github-metadata-api/metadata/user"
    owner, repo = repo_owner(repo_url)
    payload = {
        "owner": owner,
        "repo": repo,
        "userToken": token,
        "prepare": False,
    }

    def backoff(attempt: int, wait_seconds: float, reason: str) -> bool:
        """Sleep before the next attempt. Returns False when none are left."""
        if attempt >= max_attempts:
            logging.warning(f"{reason}. No attempts left, moving on.")
            return False
        logging.warning(f"{reason}. Sleeping {wait_seconds:.1f}s")
        time.sleep(wait_seconds)
        return True

    for attempt in range(1, max_attempts + 1):
        polite_delay(base_delay)

        try:
            remaining, reset_time = get_rate_limit(session, token)
            if remaining == 0 and reset_time:
                wait_for_rate_limit_reset(reset_time)

            response = session.post(request_url, json=payload, timeout=DEFAULT_TIMEOUT)

            if response.status_code == 200:
                return response.json()

            if response.status_code in (429, 403):
                retry_after = response.headers.get("Retry-After")
                if retry_after is not None:
                    wait_seconds = int(retry_after) + random.uniform(1, 3)
                else:
                    wait_seconds = min((2 ** attempt) * base_delay, 300) + random.uniform(1, 3)

                reason = (
                    f"Rate-limited on {repo_url} "
                    f"(status={response.status_code}, attempt={attempt}/{max_attempts})"
                )
                if not backoff(attempt, wait_seconds, reason):
                    break
                continue

            if response.status_code >= 500:
                wait_seconds = min((2 ** attempt) * base_delay, 300) + random.uniform(1, 3)
                reason = (
                    f"Server error on {repo_url} "
                    f"(status={response.status_code}, attempt={attempt}/{max_attempts})"
                )
                if not backoff(attempt, wait_seconds, reason):
                    break
                continue

            try:
                body = response.text[:500]
            except Exception:
                body = "<unavailable>"
            raise RuntimeError(f"Unexpected status {response.status_code}: {body}")

        except requests.RequestException as e:
            wait_seconds = min((2 ** attempt) * base_delay, 300) + random.uniform(1, 3)
            reason = f"Request failed for {repo_url} (attempt={attempt}/{max_attempts}): {e}"
            if not backoff(attempt, wait_seconds, reason):
                break

    raise RuntimeError(f"Failed after {max_attempts} attempts")


def parse_args():
    parser = argparse.ArgumentParser(description="Import GitHub metadata with resume and caching support.")

    parser.add_argument(
        "--repo",
        default=None,
        help=(
            "Import a single repository instead of the PRETOOLS listing. "
            "Accepts https://github.com/OWNER/REPO or OWNER/REPO. "
            "Ignores --resume, --retry-failed and --limit."
        ),
    )
    parser.add_argument("--resume", action="store_true", help="Skip repositories already completed in import cache.")
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="When used with --resume, also include repositories that previously failed.",
    )
    parser.add_argument(
        "--cache-file",
        default=DEFAULT_CACHE_FILE,
        help=f"Path to import cache file (default: {DEFAULT_CACHE_FILE})",
    )
    parser.add_argument(
        "--listing-cache-file",
        default=DEFAULT_LISTING_CACHE_FILE,
        help=f"Path to repository listing cache file (default: {DEFAULT_LISTING_CACHE_FILE})",
    )
    parser.add_argument(
        "--refresh-listing-cache",
        action="store_true",
        help="Rebuild repository listing from PRETOOLS instead of using cached listing.",
    )
    parser.add_argument(
        "--updated-within-days",
        type=int,
        default=None,
        dest="updated_within_days",
        help=(
            "Only import repositories whose PRETOOLS entry was updated within the last N days. "
            "Omitted (or 0/negative) imports the whole listing. Uses its own listing cache file "
            "and is ignored with --repo."
        ),
    )
    parser.add_argument(
        "--run-log-file",
        default=DEFAULT_RUN_LOG_FILE,
        help=f"Path to JSONL run log file (default: {DEFAULT_RUN_LOG_FILE})",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"Base delay between requests in seconds (default: {DEFAULT_DELAY})",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=DEFAULT_MAX_RETRIES,
        help=(
            f"Maximum attempts per repository request (default: {DEFAULT_MAX_RETRIES}). "
            f"With 1, a failing repository is recorded and skipped without any backoff wait."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of repositories to process in this run.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    load_dotenv()
    args = parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    token = os.getenv("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GITHUB_TOKEN is not set")

    ALAMBIQUE = os.getenv("ALAMBIQUE", default="alambiqueDev")
    PRETOOLS = os.getenv("PRETOOLS", default="pretoolsDev")

    cache_path = Path(args.cache_file)
    listing_cache_path = Path(args.listing_cache_file)
    run_log_path = Path(args.run_log_file)

    alambique_collection = connect_db(ALAMBIQUE)

    # The cutoff is computed here, at the CLI layer, so nothing below has to deal with
    # clocks. datetime.now() (not utc_now()) matches how PRETOOLS writes the field:
    # local naive time from datetime.now().isoformat().
    updated_since = None
    if args.updated_within_days and args.updated_within_days > 0:
        updated_since = (datetime.now() - timedelta(days=args.updated_within_days)).isoformat()
        listing_cache_path = windowed_listing_path(listing_cache_path, args.updated_within_days)

    if args.repo:
        repositories_urls = [resolve_repo_argument(args.repo)]
        logging.info(f"Single-repository mode: {repositories_urls[0]}")
    else:
        if updated_since:
            logging.info(
                f"Only repositories updated since {updated_since} "
                f"(last {args.updated_within_days} days). Listing cache: {listing_cache_path}"
            )
        pretools_collection = connect_db(PRETOOLS)
        repositories_urls = load_or_build_listing_cache(
            pretools_collection=pretools_collection,
            listing_cache_path=listing_cache_path,
            force_refresh=args.refresh_listing_cache,
            updated_since=updated_since,
        )

    cache = load_cache(cache_path)
    session = build_session(args.max_retries)

    if args.resume and not args.repo:
        completed = set(cache.get("completed", {}).keys())
        failed = set(cache.get("failed", {}).keys())

        if args.retry_failed:
            repositories_urls = [r for r in repositories_urls if r not in completed]
            logging.info(
                f"--resume with --retry-failed: skipping only completed repos. "
                f"{len(repositories_urls)} repos remain."
            )
        else:
            repositories_urls = [r for r in repositories_urls if r not in completed and r not in failed]
            logging.info(
                f"--resume: skipping completed and failed repos. "
                f"{len(repositories_urls)} repos remain."
            )

    if args.limit is not None and not args.repo:
        repositories_urls = repositories_urls[:args.limit]
        logging.info(f"Limiting this run to {len(repositories_urls)} repositories.")

    total = len(repositories_urls)
    logging.info(f"Starting import for {total} repositories.")

    for index, repository_url in enumerate(repositories_urls, start=1):
        repository_url = normalize_repo_url(repository_url)
        logging.info(f"[{index}/{total}] Retrieving info from {repository_url}")

        run_record = {
            "timestamp": utc_now(),
            "repo_url": repository_url,
            "index": index,
            "total": total,
            "status": "started",
        }
        append_jsonl(run_log_path, run_record)

        try:
            retrieved_info = get_repository_info(
                repository_url,
                token,
                session,
                base_delay=args.delay,
                max_attempts=args.max_retries,
            )
            retrieved_info = retrieved_info.get("data")
        except Exception as e:
            error_msg = str(e)
            logging.error(f"Failed to get metadata for repository: {repository_url}")
            logging.error(error_msg)

            mark_failed(cache, repository_url, error_msg)
            save_cache(cache, cache_path)

            append_jsonl(
                run_log_path,
                {
                    "timestamp": utc_now(),
                    "repo_url": repository_url,
                    "index": index,
                    "total": total,
                    "status": "request_failed",
                    "error": error_msg,
                },
            )
            continue

        if not retrieved_info:
            error_msg = "Empty or missing 'data' in response"
            logging.error(f"Failed to get usable metadata for repository: {repository_url}")

            mark_failed(cache, repository_url, error_msg)
            save_cache(cache, cache_path)

            append_jsonl(
                run_log_path,
                {
                    "timestamp": utc_now(),
                    "repo_url": repository_url,
                    "index": index,
                    "total": total,
                    "status": "empty_data",
                    "error": error_msg,
                },
            )
            continue

        try:
            identifier = "github/" + retrieved_info["name"]
            entry = {
                "data": retrieved_info,
                "@data_source": "github",
                "@source_url": repository_url,
            }
            document_w_metadata = add_metadata_to_entry(identifier, entry, alambique_collection)
            push_entry(document_w_metadata, alambique_collection)

            mark_completed(cache, repository_url, identifier)
            save_cache(cache, cache_path)

            logging.info(f"Imported {repository_url} as {identifier}")

            append_jsonl(
                run_log_path,
                {
                    "timestamp": utc_now(),
                    "repo_url": repository_url,
                    "index": index,
                    "total": total,
                    "status": "success",
                    "identifier": identifier,
                },
            )

        except Exception as e:
            error_msg = f"DB insert/update failed: {e}"
            logging.error(error_msg)

            mark_failed(cache, repository_url, error_msg)
            save_cache(cache, cache_path)

            append_jsonl(
                run_log_path,
                {
                    "timestamp": utc_now(),
                    "repo_url": repository_url,
                    "index": index,
                    "total": total,
                    "status": "db_failed",
                    "error": error_msg,
                },
            )

    logging.info(
        f"Finished. Success={cache['stats']['success']} "
        f"Failed={cache['stats']['failed']} "
        f"Processed={cache['stats']['processed']}"
    )