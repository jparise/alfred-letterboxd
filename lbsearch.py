#!/usr/bin/env python3
"""Letterboxd search tool for Alfred"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple, Protocol, TypedDict

__version__ = "0.0.0"


class AlfredIcon(TypedDict):
    path: str


class AlfredText(TypedDict, total=False):
    largetype: str


class AlfredItem(TypedDict, total=False):
    uid: str
    title: str
    subtitle: str
    valid: bool
    arg: str
    autocomplete: str
    icon: AlfredIcon
    text: AlfredText


class AsAlfredItem(Protocol):
    def as_alfred_item(self) -> AlfredItem: ...


@dataclass
class Film(AsAlfredItem):
    title: str
    year: str
    director: str
    url: str
    letterboxd_id: str

    def as_alfred_item(self) -> AlfredItem:
        title = f"{self.title} ({self.year})" if self.year else self.title
        subtitle = f"Director: {self.director}" if self.director else ""

        return AlfredItem(
            uid=f"letterboxd-film-{self.letterboxd_id}",
            title=title,
            subtitle=subtitle,
            arg=self.url,
            autocomplete=self.title,
            icon=AlfredIcon(path="icon.png"),
            text=AlfredText(largetype=self.title),
            valid=True,
        )


@dataclass
class Person(AsAlfredItem):
    name: str
    role: str
    known_for: list[str]
    url: str

    def as_alfred_item(self) -> AlfredItem:
        parts = []
        if self.role:
            parts.append(self.role.title())
        if self.known_for:
            parts.append(", ".join(self.known_for))

        # Extract the slug from URLs like ".../actor/keanu-reeves/".
        slug = self.url.rstrip("/").rsplit("/", 1)[-1] or self.name

        return AlfredItem(
            uid=f"letterboxd-person-{slug}",
            title=self.name,
            subtitle=" • ".join(parts),
            arg=self.url,
            autocomplete=self.name,
            icon=AlfredIcon(path="icon.png"),
            text=AlfredText(largetype=self.name),
            valid=True,
        )


class LetterboxdParser(HTMLParser):
    saw_result_container: bool = False

    @property
    def results(self) -> Sequence[AsAlfredItem]:
        """Return parsed results"""
        raise NotImplementedError


class LetterboxdFilmParser(LetterboxdParser):
    """HTML parser for Letterboxd film search results"""

    films: list[Film]
    current_film: Film | None
    directors: list[str]

    def __init__(self):
        super().__init__()
        self.films = []
        self.in_result = False
        self.current_film = None
        self.in_director_link = False
        self.directors = []

    @property
    def results(self) -> list[Film]:
        return self.films

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)

        # Check if we're entering a search result
        if tag == "li" and "search-result" in (attrs_dict.get("class") or ""):
            self.in_result = True
            self.saw_result_container = True
            self.current_film = Film(title="", year="", director="", url="", letterboxd_id="")
            self.directors = []

        # Extract film data from react component
        if self.in_result and tag == "div" and "react-component" in (attrs_dict.get("class") or ""):
            slug = attrs_dict.get("data-item-slug") or ""
            name = attrs_dict.get("data-item-name") or ""
            link = attrs_dict.get("data-item-link") or f"/film/{slug}/"

            if slug and self.current_film:
                self.current_film.letterboxd_id = slug
                self.current_film.url = f"https://letterboxd.com{link}"
                self.current_film.title = name

        if self.in_result and tag == "a":
            href = attrs_dict.get("href") or ""
            if "/director/" in href:
                self.in_director_link = True
            elif href.startswith("/films/year/") and self.current_film:
                self.current_film.year = href.removeprefix("/films/year/").strip("/")

    def handle_endtag(self, tag):
        if tag == "li" and self.in_result:
            # Finalize current film
            if self.current_film and self.current_film.title:
                # A film with a year link is named "Title (YEAR)".
                if year := self.current_film.year:
                    self.current_film.title = self.current_film.title.removesuffix(f" ({year})")
                self.current_film.director = ", ".join(self.directors)
                self.films.append(self.current_film)
            self.in_result = False
            self.current_film = None
            self.directors = []

        if tag == "a" and self.in_director_link:
            self.in_director_link = False

    def handle_data(self, data):
        if self.in_director_link:
            if director := data.strip():
                self.directors.append(director)


class LetterboxdPeopleParser(LetterboxdParser):
    """HTML parser for Letterboxd people search results"""

    people: list[Person]
    current_person: Person | None

    def __init__(self):
        super().__init__()
        self.people = []
        self.in_result = False
        self.current_person = None
        self.in_name_link = False
        self.in_film_link = False

    @property
    def results(self) -> list[Person]:
        return self.people

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)

        # Check if we're entering a search result - extract role from class
        if tag == "li" and "search-result" in (attrs_dict.get("class") or ""):
            self.in_result = True
            self.saw_result_container = True
            classes = (attrs_dict.get("class") or "").split()
            # Role is the modifier class after "-contributor", like "-actor" or "-studio".
            role = next((c[1:] for c in classes if c.startswith("-") and c != "-contributor"), "")
            self.current_person = Person(name="", role=role, known_for=[], url="")

        # Track name link in h2
        if self.in_result and tag == "a":
            href = attrs_dict.get("href") or ""
            classes = attrs_dict.get("class") or ""
            # First link in h2 is the person's name
            if href and self.current_person and not self.current_person.url:
                self.in_name_link = True
                self.current_person.url = f"https://letterboxd.com{href}"
            # Film links have text-slug class
            elif "text-slug" in classes:
                self.in_film_link = True

    def handle_endtag(self, tag):
        if tag == "li" and self.in_result:
            # Finalize current person
            if self.current_person and self.current_person.name:
                self.people.append(self.current_person)
            self.in_result = False
            self.current_person = None

        if tag == "a":
            if self.in_name_link:
                self.in_name_link = False
            if self.in_film_link:
                self.in_film_link = False

    def handle_data(self, data):
        if self.in_name_link and self.current_person:
            self.current_person.name = data.strip()
        elif self.in_film_link and self.current_person:
            if film := data.strip():
                self.current_person.known_for.append(film)


class Cache:
    """File-based cache with TTL management"""

    def __init__(self, ttl: timedelta, path: Path | str | None = None):
        self.dir = Path(
            path
            or os.getenv("alfred_workflow_cache")
            or os.path.join(tempfile.gettempdir(), "alfred-letterboxd")
        )
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.ttl = ttl

    def __repr__(self) -> str:
        return f"Cache(dir='{self.dir}', ttl={self.ttl})"

    def _key_to_filename(self, key: str) -> Path:
        hash_obj = hashlib.md5(key.encode(), usedforsecurity=False)
        return self.dir / f"{hash_obj.hexdigest()}.json"

    def _is_expired(self, filepath: Path) -> bool:
        mtime = datetime.fromtimestamp(filepath.stat().st_mtime)
        return datetime.now() - mtime > self.ttl

    def get(self, key: str) -> list[AlfredItem] | None:
        path = self._key_to_filename(key)
        try:
            if self._is_expired(path):
                path.unlink(missing_ok=True)
                return None
            with open(path) as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

    def set(self, key: str, items: list[AlfredItem]):
        path = self._key_to_filename(key)
        try:
            with open(path, "w") as f:
                json.dump(items, f)
        except OSError:
            pass

    def prune(self):
        """Remove expired cache entries"""
        try:
            for path in self.dir.iterdir():
                if not (path.is_file() and path.suffix == ".json"):
                    continue
                if self._is_expired(path):
                    path.unlink(missing_ok=True)
        except OSError:
            pass


class LetterboxdClient:
    """HTTP client for Letterboxd searches"""

    RETRYABLE_STATUSES = frozenset({403, 408, 429, 500, 502, 503, 504})
    RETRY_DELAY = 0.5

    def __init__(self, timeout: float = 5):
        # Send a consistent Chrome-like fingerprint.
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Upgrade-Insecure-Requests": "1",
            "sec-ch-ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"macOS"',
            "sec-fetch-dest": "document",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "none",
            "sec-fetch-user": "?1",
        }
        self.timeout = timeout
        self.ssl_context = None
        if sys.version_info < (3, 10):
            self.ssl_context = ssl.create_default_context()
            self.ssl_context.set_alpn_protocols(["http/1.1"])

    def search(self, format_url: str, query: str, attempts: int = 2) -> str:
        url = format_url.format(urllib.parse.quote_plus(query.lower()))
        for remaining in reversed(range(max(1, attempts))):
            req = urllib.request.Request(url, headers=self.headers)
            try:
                with urllib.request.urlopen(
                    req, timeout=self.timeout, context=self.ssl_context
                ) as r:
                    return r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                if not remaining or e.code not in self.RETRYABLE_STATUSES:
                    raise
            except (http.client.HTTPException, urllib.error.URLError, socket.timeout):
                if not remaining:
                    raise
            time.sleep(self.RETRY_DELAY)
        raise RuntimeError("unreachable")


def alfred_output(items: list[AlfredItem]):
    response = {"items": items}
    print(json.dumps(response, indent=2))


def alfred_error(message: str):
    alfred_output([{"title": "Error", "subtitle": message, "valid": False}])


def alfred_message(title: str, subtitle: str):
    alfred_output([{"title": title, "subtitle": subtitle, "valid": False}])


def alfred_action_item(title: str, subtitle: str, url: str):
    alfred_output([{"title": title, "subtitle": subtitle, "arg": url, "valid": True}])


def search(
    client: LetterboxdClient,
    typ: str,
    url_pattern: str,
    query: str,
    parser: LetterboxdParser,
    limit: int = 10,
    cache: Cache | None = None,
):
    cache_key = f"{typ}:{query.lower()}:{limit}:{__version__}"
    if cache is not None:
        if cached := cache.get(cache_key):
            alfred_output(cached)
            return

    try:
        html = client.search(url_pattern, query)
    except http.client.HTTPException as e:
        alfred_error(f"Network error: {type(e).__name__}")
        return
    except urllib.error.HTTPError as e:
        alfred_error(f"Letterboxd returned HTTP {e.code}")
        return
    except socket.timeout:
        alfred_error("Network error: timed out")
        return
    except urllib.error.URLError as e:
        # e.reason can be an OSError/SSLError with a multi-line str.
        reason = str(e.reason).splitlines()[0] if e.reason else "unknown"
        alfred_error(f"Network error: {reason}")
        return

    try:
        parser.feed(html)
    except Exception as e:
        alfred_error(f"Failed to parse search results: {e}")
        return

    items = [f.as_alfred_item() for f in parser.results[:limit]]
    if not items:
        if parser.saw_result_container:
            issue_url = (
                "https://github.com/jparise/alfred-letterboxd/issues/new?"
                + urllib.parse.urlencode(
                    {
                        "template": "search-format.yml",
                        "version": __version__,
                        "type": typ,
                    }
                )
            )
            alfred_action_item(
                "Unable to read Letterboxd search results",
                "The search response format has changed. Press ↩ to report this.",
                issue_url,
            )
        else:
            alfred_message("No results found", f'No {typ} results for "{query}"')
        return

    if cache is not None:
        cache.set(cache_key, items)

    alfred_output(items)


class SearchSpec(NamedTuple):
    url_pattern: str
    parser: type[LetterboxdParser]


SEARCH_SPECS: dict[str, SearchSpec] = {
    "films": SearchSpec(
        "https://letterboxd.com/s/search/films/{}/",
        LetterboxdFilmParser,
    ),
    "people": SearchSpec(
        "https://letterboxd.com/s/search/cast-crew/{}/",
        LetterboxdPeopleParser,
    ),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-cache", dest="cache", action="store_false", help="disable the cache")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("type", choices=SEARCH_SPECS, help="Search type")
    parser.add_argument("query", help="Search query")

    args = parser.parse_args()
    query = " ".join(args.query.split())

    if not query:
        alfred_output([])
        return

    client = LetterboxdClient()

    cache = None
    if args.cache:
        try:
            cache = Cache(timedelta(minutes=15))
        except Exception:
            cache = None

    spec = SEARCH_SPECS[args.type]

    try:
        search(
            client,
            args.type,
            spec.url_pattern,
            query,
            spec.parser(),
            cache=cache,
        )
    except Exception as e:
        alfred_error(f"Search failed: {e}")

    if cache is not None:
        cache.prune()


if __name__ == "__main__":
    main()
