"""settings.modules.song_id"""
from __future__ import annotations

from pydantic import BaseModel

from ...config import advanced


class SongIdSettings(BaseModel):
    # Shazam via a RapidAPI endpoint; the host picks the API variant (see tools.py)
    shazam_host: str = advanced("shazam.p.rapidapi.com", group="Song ID", title="Shazam API host",
                                description="The RapidAPI host of the Shazam API you subscribed to.", required=True)
    # How many seconds are sent is 5 unless the request names a number (tools.LISTEN_S), and what is
    # heard while "Listen to" (Voice tab) is Automatic is the PC's audio: neither is a setting.
