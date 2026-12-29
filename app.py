YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "format": "(bestaudio/best)[protocol~='^https?$']/best",
    "extractor_args": {
        "youtube": {
            "player_client": ["android", "ios", "web"]
        }
    },
}
