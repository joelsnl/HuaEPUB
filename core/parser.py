# Author: joelsnl and Anthropic Claude
"""
Base parser, Chapter / NovelInfo dataclasses, and the parser registry.

Site layouts live in parsers/sites.json (SiteConfigParser). Unknown hosts
use parsers/generic.py. Do not add per-site Python modules.
Chapter.used_heuristic is set when content selectors miss and the density
heuristic is used instead.
"""

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from bs4 import BeautifulSoup

# Try curl_cffi first (best TLS fingerprinting, lightweight)
HTTP_CLIENT = None
CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_CURL_IPRESOLVE_V4 = 1

try:
    from curl_cffi.requests import Session as CurlSession
    HTTP_CLIENT = "curl_cffi"
    print("Using curl_cffi (Chrome TLS fingerprinting)")
except ImportError:
    pass

# Fallback to requests
if not HTTP_CLIENT:
    HTTP_CLIENT = "requests"
    print("Warning: curl_cffi not installed. Run: pip install curl_cffi")


def create_http_session(*, ipv4: bool = False, pool_size: Optional[int] = None):
    """
    Create an HTTP session with Chrome TLS impersonation when curl_cffi
    is available, falling back to a plain requests session.
    Shared by parsers, the app (cover preview), and the EPUB builder.

    ipv4/pool_size are off by default (parser fetches). Translate workers
    pass them so unofficial Google/Microsoft sessions prefer IPv4 and reuse
    a connection pool.
    """
    try:
        from core.utils import sanitize_runtime_env
        sanitize_runtime_env()
    except Exception:
        pass
    if HTTP_CLIENT == "curl_cffi":
        curl_kw = {"impersonate": "chrome120"}
        try:
            from curl_cffi import CurlOpt
            # A connection that is open but stalled (near-zero bytes/sec, e.g. a
            # host serving a JS challenge page the client can't pass, or a
            # slow-loris-style hang) does not always end on its own even though a
            # per-request `timeout` is set — see core.utils.run_with_deadline's
            # docstring. LOW_SPEED_LIMIT/TIME is libcurl's own, independent
            # guard against exactly that: it aborts once the transfer rate drops
            # below 1 byte/s for 30s straight, enforced inside libcurl's C
            # transfer loop rather than by Python code waiting on the result.
            curl_opts = {CurlOpt.LOW_SPEED_LIMIT: 1, CurlOpt.LOW_SPEED_TIME: 30}
            if ipv4:
                curl_opts[CurlOpt.IPRESOLVE] = _CURL_IPRESOLVE_V4
            curl_kw["curl_options"] = curl_opts
        except Exception:
            pass
        try:
            return CurlSession(**curl_kw)
        except TypeError:
            return CurlSession(impersonate="chrome120")
    import requests
    session = requests.Session()
    session.headers.update({"User-Agent": CHROME_UA})
    if pool_size:
        try:
            from requests.adapters import HTTPAdapter
            size = max(8, int(pool_size or 8))
            adapter = HTTPAdapter(
                pool_connections=size, pool_maxsize=size, max_retries=0
            )
            session.mount("https://", adapter)
            session.mount("http://", adapter)
        except Exception:
            pass
    return session


@dataclass
class Chapter:
    """Represents a single chapter."""
    title: str
    url: str
    content: str = ""
    index: int = 0
    # True when sites.json content selectors missed and GenericParser guessed.
    used_heuristic: bool = False
    # Apply-as-you-go: cleaned Chinese HTML + (original, translated) pairs.
    # translated_content is English HTML for preview; content stays source.
    cleaned_html: str = ""
    translated_content: str = ""
    translation_applied: bool = False
    translation_pairs: List[Tuple[str, str]] = field(default_factory=list)
    
    def __str__(self):
        return f"Chapter {self.index}: {self.title}"


@dataclass 
class NovelInfo:
    """Metadata about a novel."""
    title: str
    author: str = "Unknown"
    description: str = ""
    cover_url: Optional[str] = None
    language: str = "zh"
    tags: List[str] = field(default_factory=list)
    source_url: str = ""


class BaseParser(ABC):
    """
    Base class for site parsers.

    Configured hosts use SiteConfigParser (parsers/sites.json). Unknown
    hosts fall through to GenericParser.
    """
    
    # Subclasses should set these
    SITE_NAME = "Unknown"
    SITE_DOMAINS = []  # e.g., ["twkan.com", "www.twkan.com"]
    
    def __init__(self):
        self.session = create_http_session()
        
        # Rate limiting — default 2 seconds between requests
        self.request_delay = 2.0
        # 429 retry delays in seconds
        self.rate_limit_delays = [15, 30, 60, 120]
        self.request_timeout: float | tuple = 30
        self.fetch_retries = 3
        self._encoding: Optional[str] = None
        self._referer: Optional[str] = None
        self._toc_incomplete = False
        self._check_fetch = False
    
    @classmethod
    def can_handle(cls, url: str) -> bool:
        """Check if this parser can handle the given URL."""
        for domain in cls.SITE_DOMAINS:
            if domain in url.lower():
                return True
        return False
    
    @abstractmethod
    def get_novel_info(self, url: str) -> NovelInfo:
        pass
    
    @abstractmethod
    def get_chapter_list(self, url: str) -> List[Chapter]:
        pass
    
    @abstractmethod
    def get_chapter_content(self, chapter: Chapter) -> str:
        pass
    
    def _apply_referer(self, referer: Optional[str] = None):
        ref = referer or self._referer
        if not ref:
            return
        try:
            self.session.headers["Referer"] = ref
        except Exception:
            pass

    def _html_from_response(self, response) -> str:
        if self._encoding:
            return response.content.decode(self._encoding, errors="replace")
        return response.text

    def fetch_page(self, url: str, retries: Optional[int] = None) -> BeautifulSoup:
        """Fetch a page and return BeautifulSoup. Retry/429 logic lives in fetch_html."""
        return BeautifulSoup(self.fetch_html(url, retries=retries), "lxml")
    
    def fetch_html(self, url: str, retries: Optional[int] = None) -> str:
        """Fetch page and return raw HTML string with 429 handling."""
        from core.security import UnsafeURLError, safe_http_request

        if retries is None:
            retries = int(getattr(self, "fetch_retries", 3) or 3)
        retries = max(1, retries)
        timeout = getattr(self, "request_timeout", 30)
        last_error = None
        rate_limit_retry = 0
        
        for attempt in range(retries):
            try:
                self._apply_referer()
                response = safe_http_request(
                    self.session, "GET", url, allow_http=True, timeout=timeout
                )
                
                # Check for 429 specifically
                if response.status_code == 429:
                    if rate_limit_retry < len(self.rate_limit_delays):
                        wait = self.rate_limit_delays[rate_limit_retry]
                        print(f"  Rate limited (429). Waiting {wait}s before retry...")
                        time.sleep(wait)
                        rate_limit_retry += 1
                        continue
                
                response.raise_for_status()
                self._referer = url
                return self._html_from_response(response)

            except UnsafeURLError as e:
                raise ValueError(f"Blocked URL: {e}") from e
            except Exception as e:
                last_error = e
                error_str = str(e)
                
                if '429' in error_str:
                    if rate_limit_retry < len(self.rate_limit_delays):
                        wait = self.rate_limit_delays[rate_limit_retry]
                        print(f"  Rate limited (429). Waiting {wait}s before retry...")
                        time.sleep(wait)
                        rate_limit_retry += 1
                        continue
                
                print(f"  Attempt {attempt + 1}/{retries} failed: {e}")
                if attempt < retries - 1:
                    if getattr(self, "_check_fetch", False):
                        time.sleep(1)
                    else:
                        time.sleep(2 ** (attempt + 1))
        
        raise last_error


# Registry of all parsers
_parser_registry: List[type] = []


def register_parser(parser_class: type):
    """Decorator to register a parser class."""
    _parser_registry.append(parser_class)
    return parser_class


def get_parser_for_url(url: str) -> Optional[BaseParser]:
    """Find and instantiate the appropriate parser for a URL."""
    for parser_class in _parser_registry:
        if parser_class.can_handle(url):
            factory = getattr(parser_class, "for_url", None)
            if callable(factory):
                return factory(url)
            return parser_class()
    return None


def fetch_info_and_chapters(parser, url: str) -> Tuple[NovelInfo, List[Chapter]]:
    """Info + TOC. Uses fetch_all_parallel when the parser implements it."""
    fetch = getattr(parser, "fetch_all_parallel", None)
    if callable(fetch):
        return fetch(url)
    return parser.get_novel_info(url), parser.get_chapter_list(url)


def get_supported_sites() -> List[str]:
    """Get list of all supported site names."""
    names: List[str] = []
    for p in _parser_registry:
        extra = getattr(p, "configured_site_names", None)
        if callable(extra):
            names.extend(extra())
        else:
            names.append(p.SITE_NAME)
    return names


def cleanup_browser():
    """Placeholder for compatibility."""
    pass
