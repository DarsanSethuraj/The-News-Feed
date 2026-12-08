import requests
from bs4 import BeautifulSoup
import json

import Scrapers.asianet_scraper
import Scrapers.madhyamam_scraper
import Scrapers.news18_scraper



BANNED_PHRASES = [
    "read more",
    "advertisement",
    "newsletter",
    "subscribe",
    ]

SCRAPER_REGISTRY = {
    "asianetnews.com": Scrapers.asianet_scraper.asianet_scraper,
    "madhyamam.com": Scrapers.madhyamam_scraper.madhyamam_scraper,
    "malayalam.news18.com": Scrapers.news18_scraper.news18_scraper
}

def scrape_article(url: str, playwright_context=None):
    for domain, scraper in SCRAPER_REGISTRY.items():
        if domain in url:
            if domain == "madhyamam.com":
                return scraper(url, playwright_context=playwright_context)
            return scraper(url)

