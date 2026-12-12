"""
MoodTune - AI-Powered Emotion-Based Music Recommender
Copyright (c) 2026 NFS Programming
Licensed under MIT License

FastAPI Backend Server
Handles emotion prediction and music recommendations
"""

import logging
import os
import re
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from typing import Literal

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from predict import predict_top_k_emotions
from recommender.emotion_to_music import (
    get_music_recommendation,
    get_playlist_link,
    get_specific_song_recommendations,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("moodtune.api")

# Disable interactive docs in production unless explicitly enabled
_enable_docs = os.getenv("ENABLE_API_DOCS", "false").lower() == "true"
app = FastAPI(
    title="MoodTune API",
    version="1.0.0",
    docs_url="/docs" if _enable_docs else None,
    redoc_url="/redoc" if _enable_docs else None,
    openapi_url="/openapi.json" if _enable_docs else None,
)

# Strict CORS configuration driven by environment variable
_raw_origins = os.getenv(
    "CORS_ORIGINS",
    "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000",
)
ALLOWED_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip() and o.strip() != "*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)

# Sliding-window in-memory rate limiter per client IP
RATE_LIMIT_PER_MINUTE = max(1, int(os.getenv("RATE_LIMIT_PER_MINUTE", "60")))
_rate_buckets: dict[str, deque[float]] = defaultdict(deque)
_rate_lock = threading.Lock()


@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    # Rate limit non-health API endpoints
    if request.url.path != "/" and request.method != "OPTIONS":
        forwarded = request.headers.get("X-Forwarded-For")
        client_ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown")
        now = time.monotonic()
        cutoff = now - 60.0
        with _rate_lock:
            bucket = _rate_buckets[client_ip]
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= RATE_LIMIT_PER_MINUTE:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Please try again shortly."},
                )
            bucket.append(now)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Cache-Control"] = "no-store"
    return response


class TextRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)
    model: Literal["simple", "advanced"] = "simple"


class SongRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    artist: str = Field(..., min_length=1, max_length=200)


@app.post("/predict")
def predict(request: TextRequest):
    """Analyze text emotion and return music recommendations"""
    try:
        cleaned_text = request.text.strip()
        if not cleaned_text:
            raise HTTPException(status_code=400, detail="Input text cannot be empty.")

        request_classifier = "simple" if request.model == "simple" else None
        top_emotions = predict_top_k_emotions(cleaned_text, k=3, classifier=request_classifier)
        if not top_emotions:
            raise HTTPException(status_code=400, detail="Could not analyze input text.")

        dominant_emotion = top_emotions[0]["label"]
        confidence = top_emotions[0]["score"]

        songs = get_specific_song_recommendations(dominant_emotion)
        genres = get_music_recommendation(dominant_emotion)
        playlist_link = get_playlist_link(dominant_emotion)

        return {
            "mood": dominant_emotion,
            "confidence": confidence,
            "emotions": top_emotions,
            "recommendations": songs,
            "genres": genres,
            "playlist_link": playlist_link,
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Emotion prediction failed")
        raise HTTPException(status_code=500, detail="Emotion prediction failed.")


@app.get("/")
def read_root():
    """API health check"""
    return {"status": "MoodTune API is running", "version": "1.0.0"}


@app.post("/get_youtube_id")
def get_youtube_id(request: SongRequest):
    """Fetch YouTube video ID for a song"""
    try:
        query = f"{request.title.strip()} {request.artist.strip()} Audio"
        encoded_query = urllib.parse.quote_plus(query)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }
        search_url = f"https://www.youtube.com/results?search_query={encoded_query}"
        response = requests.get(search_url, headers=headers, timeout=10)
        response.raise_for_status()

        video_ids = re.findall(r'\"videoId\":\"([a-zA-Z0-9_-]{11})\"', response.text)
        if video_ids:
            return {"video_id": video_ids[0]}

        watch_ids = re.findall(r'/watch\?v=([a-zA-Z0-9_-]{11})', response.text)
        if watch_ids:
            return {"video_id": watch_ids[0]}

        raise HTTPException(status_code=404, detail="Song not found on YouTube")
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to fetch YouTube video ID")
        raise HTTPException(status_code=500, detail="Failed to fetch YouTube video ID.")


@app.post("/get_youtube_audio")
def get_youtube_audio(request: SongRequest):
    """Extract YouTube audio stream URL for full song playback"""
    try:
        import yt_dlp

        safe_title = re.sub(r"[\r\n\x00-\x1f]", " ", request.title).strip()
        safe_artist = re.sub(r"[\r\n\x00-\x1f]", " ", request.artist).strip()
        search_query = f"ytsearch1:{safe_title} {safe_artist} Audio"

        ydl_opts = {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "extract_flat": False,
            "default_search": "ytsearch",
            "noplaylist": True,
            "socket_timeout": 10,
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(search_query, download=False)
                video = info["entries"][0] if info and "entries" in info and info["entries"] else info
                if not video:
                    return {"video_id": None, "audio_url": None}

                if "url" in video:
                    audio_url = video["url"]
                elif "formats" in video and video["formats"]:
                    audio_formats = [f for f in video["formats"] if f.get("acodec") != "none"]
                    audio_url = audio_formats[-1]["url"] if audio_formats else video["formats"][-1]["url"]
                else:
                    return {"video_id": video.get("id"), "audio_url": None}

                return {
                    "audio_url": audio_url,
                    "video_id": video.get("id"),
                    "title": video.get("title"),
                    "duration": video.get("duration"),
                }
            except Exception:
                logger.exception("yt-dlp extraction error")
                return {"audio_url": None, "error": "Audio extraction failed."}
    except ImportError:
        logger.warning("yt-dlp not installed")
        return {"audio_url": None, "error": "Audio extraction service unavailable."}
    except Exception:
        logger.exception("Error fetching YouTube audio")
        raise HTTPException(status_code=500, detail="Failed to extract audio stream.")


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
