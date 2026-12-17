from datetime import datetime
from typing import Any

# What each listing table stored before its listing's shared facts moved to `events`.

OLD_LAN: dict[str, Any] = {
    "name": "Frag Fest",
    "date": "Oct 30th - Nov 1st, 2026",
    "location": "Columbus, OH",
    "details": ["Double elimination", "Bring your own controller"],
    "fee_details": ["$120 per team"],
    "url": "https://fragfest.example.com",
    "header_img": "https://images.example.com/header.png",
    "banner_img": "pending",
    "status": "approved",
    "verified": True,
    "archived": True,
    "game": "Halo",
    "path": "/frag-fest",
    "lat": 39.96,
    "long": -82.99,
    "updated_at": datetime(2026, 1, 2, 3, 4, 5),
    "seo_title": "Frag Fest | uSync",
    "seo_description": None,
    "usync_pass": True,
}

# What every listing other than a LAN stored.
OLD_LISTING: dict[str, Any] = {
    "name": "Ladder League",
    "header_img": "https://images.example.com/header.png",
    "banner_img": "pending",
    "status": "approved",
    "verified": True,
    "game": "Halo",
    "path": "/ladder-league",
    "updated_at": datetime(2026, 1, 2, 3, 4, 5),
    "seo_title": "Ladder League | uSync",
    "seo_description": None,
}
OLD_LEAGUE: dict[str, Any] = OLD_LISTING | {
    "details": ["8 week season", "Playoffs for the top 8"],
    "fee_details": ["$40 per team"],
    "url": "https://ladder.example.com",
    "seasonality": "Fall 2026",
    "region": "NA",
    "team_size": "5v5",
    "group": None,
    "is_hs": False,
    "is_college": True,
}
OLD_PARENT: dict[str, Any] = OLD_LISTING | {"name": "Scholars League", "path": "scholars-league"}
OLD_PLATFORM: dict[str, Any] = OLD_LISTING | {
    "details": ["Matches start within 5 minutes"],
    "fee_details": [],
    "url": "https://cash.example.com",
    "restrictions": "{}",
    "availability": ["PC"],
}
