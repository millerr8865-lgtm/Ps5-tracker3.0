"""Catalog + defaults. Retailers, models and price caps are chosen from the dashboard.
Edit this file only to change timing, default caps, or the retailer directory."""

NTFY_TOPIC_DEFAULT = ""
SITE_DELAY = (8, 15)     # seconds between pages
ROUND_DELAY = (30, 60)   # seconds between full rounds
COOLDOWN = 600           # seconds before re-alerting on the same page
RESOLVE_RETRY = 1800     # seconds before retrying a page the bot couldn't find

# US prices set by Sony on April 2, 2026. Caps default to these (refurbished = Sony's
# Certified Refurbished price). PS5 Pro refurbished has no confirmed price: set your own.
MODELS = {
    "slim_digital": {"label": "PS5 Slim - Digital Edition", "inc": r"digital", "exc": r"\bpro\b",
                     "cap_new": 599.99, "cap_refurb": 499.00, "search": "ps5 digital edition console"},
    "slim_disc": {"label": "PS5 Slim - Disc Edition", "inc": "", "exc": r"digital|\bpro\b",
                  "cap_new": 649.99, "cap_refurb": 549.00, "search": "ps5 console disc edition"},
    "pro": {"label": "PS5 Pro", "inc": r"\bpro\b", "exc": "",
            "cap_new": 899.99, "cap_refurb": None, "search": "ps5 pro console"},
}

# search / search_refurb: where the bot looks to find the right product page by itself.
# {q} is replaced with the model's search words. search_refurb only exists for Sony.
RETAILERS = [
    {"name": "PlayStation Direct", "tag": "Official - Sony", "domain": "playstation.com",
     "search": "https://direct.playstation.com/en-us/hardware/ps5",
     "search_refurb": "https://direct.playstation.com/en-us/certified-refurbished",
     "notes": ["Sony's own store, always retail price.",
               "Sells new and Certified Refurbished consoles (12-month warranty).",
               "Stock drops are brief and often limited per customer."],
     "links": [["Browse PS5 consoles", "https://direct.playstation.com/en-us/hardware/ps5"],
               ["Browse Certified Refurbished", "https://direct.playstation.com/en-us/certified-refurbished"]],
     "cart_url": None},
    {"name": "Best Buy", "tag": "Major retailer", "domain": "bestbuy.com",
     "search": "https://www.bestbuy.com/site/searchpage.jsp?st={q}",
     "notes": ["Also lists third-party sellers at inflated prices.",
               "Only buy listings that say Sold by Best Buy."],
     "links": [["Search PS5 consoles", "https://www.bestbuy.com/site/searchpage.jsp?st=ps5+console"]],
     "cart_url": "https://www.bestbuy.com/cart"},
    {"name": "Target", "tag": "Major retailer", "domain": "target.com",
     "search": "https://www.target.com/s?searchTerm={q}",
     "notes": ["Check for Sold and shipped by Target.",
               "Limited online restocks; in-store pickup sometimes shows up."],
     "links": [["Search PS5 consoles", "https://www.target.com/s?searchTerm=ps5+console"]],
     "cart_url": "https://www.target.com/cart"},
    {"name": "Walmart", "tag": "Major retailer", "domain": "walmart.com",
     "search": "https://www.walmart.com/search?q={q}",
     "notes": ["Marketplace sellers often list at inflated prices.",
               "Only buy listings Sold and shipped by Walmart.com.",
               "Local pickup/delivery stock can differ by zip code."],
     "links": [["Search PS5 consoles", "https://www.walmart.com/search?q=ps5+console"]],
     "cart_url": "https://www.walmart.com/cart"},
    {"name": "Amazon", "tag": "Major retailer", "domain": "amazon.com",
     "search": "https://www.amazon.com/s?k={q}",
     "notes": ["Third-party sellers are common and often overpriced.",
               "Only buy listings that say Ships from and sold by Amazon.com."],
     "links": [["Search PS5 consoles", "https://www.amazon.com/s?k=ps5+console"]],
     "cart_url": "https://www.amazon.com/gp/cart/view.html"},
    {"name": "Newegg", "tag": "Electronics retailer", "domain": "newegg.com",
     "search": "https://www.newegg.com/p/pl?d={q}",
     "notes": ["Has a marketplace too: check the seller is Newegg itself."],
     "links": [["Browse PS5", "https://www.newegg.com/p/pl?N=101696840&d=PS5&isdeptsrh=1"]],
     "cart_url": "https://secure.newegg.com/shop/cart"},
]

# Verified Sony product pages, used as-is (no searching needed). Keys are page ids:
# <retailer name, lowercase with underscores>-<model>-<condition>
KNOWN_URLS = {
    "playstation_direct-slim_digital-refurb": "https://direct.playstation.com/en-us/buy-consoles/certified-refurbished-playstation5-digital-edition-console-model-group-slim-and-dualsense-controller-cosmic-red",
    "playstation_direct-slim_disc-refurb": "https://direct.playstation.com/en-us/buy-consoles/certified-refurbished-playstation5-console-model-group-slim-and-dualsense-controller-midnight-black",
}
