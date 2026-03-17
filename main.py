import os
import json
import time
import random
import logging
import argparse
from pathlib import Path
from datetime import datetime

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

from utils import connect_db, push_entry, add_metadata_to_entry


DEFAULT_CACHE_FILE = "github_import_cache.json"
DEFAULT_LISTING_CACHE_FILE = "repos_to_import.json"
DEFAULT_RUN_LOG_FILE = "import_run.jsonl"
DEFAULT_DELAY = 1.5
DEFAULT_MAX_RETRIES = 6
DEFAULT_TIMEOUT = 60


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


def get_pretools_repositories(pretools_collection):
    pipeline = [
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

    return sorted(repositories)


def load_or_build_listing_cache(pretools_collection, listing_cache_path: Path, force_refresh: bool):
    if listing_cache_path.exists() and not force_refresh:
        repos = load_json_file(listing_cache_path, default=[])
        repos = [normalize_repo_url(r) for r in repos]
        repos = sorted(set(repos))
        logging.info(f"Loaded {len(repos)} repositories from listing cache: {listing_cache_path}")
        return repos

    repos = get_pretools_repositories(pretools_collection)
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

                logging.warning(
                    f"Rate-limited on {repo_url} "
                    f"(status={response.status_code}, attempt={attempt}/{max_attempts}). "
                    f"Sleeping {wait_seconds:.1f}s"
                )
                time.sleep(wait_seconds)
                continue

            if response.status_code >= 500:
                wait_seconds = min((2 ** attempt) * base_delay, 300) + random.uniform(1, 3)
                logging.warning(
                    f"Server error on {repo_url} "
                    f"(status={response.status_code}, attempt={attempt}/{max_attempts}). "
                    f"Sleeping {wait_seconds:.1f}s"
                )
                time.sleep(wait_seconds)
                continue

            try:
                body = response.text[:500]
            except Exception:
                body = "<unavailable>"
            raise RuntimeError(f"Unexpected status {response.status_code}: {body}")

        except requests.RequestException as e:
            wait_seconds = min((2 ** attempt) * base_delay, 300) + random.uniform(1, 3)
            logging.warning(
                f"Request failed for {repo_url} "
                f"(attempt={attempt}/{max_attempts}): {e}. "
                f"Sleeping {wait_seconds:.1f}s"
            )
            time.sleep(wait_seconds)

    raise RuntimeError(f"Failed after {max_attempts} attempts")


def parse_args():
    parser = argparse.ArgumentParser(description="Import GitHub metadata with resume and caching support.")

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
        help=f"Maximum attempts per repository request (default: {DEFAULT_MAX_RETRIES})",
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
    pretools_collection = connect_db(PRETOOLS)

    repositories_urls = load_or_build_listing_cache(
        pretools_collection=pretools_collection,
        listing_cache_path=listing_cache_path,
        force_refresh=args.refresh_listing_cache,
    )

    cache = load_cache(cache_path)
    session = build_session(args.max_retries)

    if args.resume:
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

    if args.limit is not None:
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