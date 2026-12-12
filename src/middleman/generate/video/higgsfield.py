"""Higgsfield API: keyframe image (Soul) + image-to-video (Kling) via REST.

Docs: https://docs.higgsfield.ai - submit to /{endpoint}, poll status_url, outputs in
images[].url / video.url, price via POST /estimate/{endpoint}, cancel via cancel_url (queued only).
Auth: `Authorization: Key <api-key>` where <api-key> is the complete key copied from open.higgsfield.ai.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from tenacity import RetryCallState, retry, retry_if_exception, stop_after_attempt, wait_exponential

from middleman.config import HiggsfieldSettings
from middleman.generate.video.base import ProviderError, SceneRequest, SceneResult, VideoProvider, download

log = logging.getLogger(__name__)

TERMINAL_FAIL = {"failed", "nsfw", "canceled", "cancelled"}
NSFW_TRIES = 3  # a flagged output is generated again this many times in all
MAX_RETRY_AFTER_S = 120
REF_TTL_S = 6 * 3600  # an uploaded character sheet's URL is reused this long (each video sends the same sheets)
_uploaded: dict[tuple[str, int], tuple[str, float]] = {}  # (path, mtime) -> (public url, when uploaded)
_uploaded_lock = threading.Lock()
# Client errors that will not succeed on retry; the hint is shown in Telegram / the terminal.
ERROR_HINTS = {
    401: "invalid API key: check HF_API_KEY in .env (paste the key from open.higgsfield.ai as-is)",
    403: "insufficient API balance: top up at open.higgsfield.ai (separate from a higgsfield.ai plan)",
    404: "model not found or not available to this account: check the endpoint in config/settings.yaml",
    422: "request rejected by the model's input schema",
    423: "model is temporarily blocked",
}


def _retryable(e: BaseException) -> bool:
    if isinstance(e, httpx.TransportError):
        return True
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code == 429 or e.response.status_code >= 500
    return False


_backoff = wait_exponential(min=2, max=30)


def _wait(state: RetryCallState) -> float:
    """Honour Retry-After (429 queue full / 503) when the API sends it, else exponential backoff."""
    e = state.outcome.exception() if state.outcome else None
    if isinstance(e, httpx.HTTPStatusError):
        ra = e.response.headers.get("Retry-After")
        if ra and ra.strip().isdigit():
            return min(float(ra), MAX_RETRY_AFTER_S)
    return _backoff(state)


class HiggsfieldProvider(VideoProvider):
    name = "higgsfield"
    min_clip_s = 3
    max_clip_s = 15

    def __init__(self, cfg: HiggsfieldSettings, api_key: str, http: httpx.Client | None = None):
        self.cfg = cfg
        self.http = http or httpx.Client(
            base_url=cfg.base_url,
            headers={"Authorization": f"Key {api_key}", "Content-Type": "application/json"},
            timeout=httpx.Timeout(60, connect=15),
        )

    # ------------------------------------------------------------ http

    # Retrying a submit is safe: the same Idempotency-Key returns the original request without a new charge.
    @retry(retry=retry_if_exception(_retryable), stop=stop_after_attempt(4), wait=_wait, reraise=True)
    def _post(self, path: str, body: dict[str, Any], idempotency_key: str | None = None) -> dict[str, Any]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        r = self.http.post("/" + path.lstrip("/"), json=body, headers=headers)
        if r.status_code >= 400:
            if r.status_code < 500 and r.status_code != 429:
                hint = ERROR_HINTS.get(r.status_code, "")
                raise ProviderError(f"Higgsfield {path} -> {r.status_code}{': ' + hint if hint else ''} | {r.text[:300]}")
            r.raise_for_status()
        return r.json()

    @retry(retry=retry_if_exception(_retryable), stop=stop_after_attempt(5), wait=_wait, reraise=True)
    def _get(self, url: str) -> dict[str, Any]:
        r = self.http.get(url)
        r.raise_for_status()
        return r.json()

    def cancel(self, cancel_url: str) -> bool:
        """Ask the API to cancel. Only queued requests can be canceled; a running one returns 400."""
        try:
            r = self.http.post(cancel_url)
        except httpx.HTTPError as e:
            log.warning("Higgsfield cancel failed: %s", e)
            return False
        if r.status_code >= 400:
            log.warning("Higgsfield cancel -> %s (already running or finished; it may still be charged)", r.status_code)
        return r.status_code < 400

    def _estimate(self, endpoint: str, args: dict[str, Any]) -> float | None:
        try:
            res = self._post(f"estimate/{endpoint}", args)
        except (ProviderError, httpx.HTTPError) as e:
            log.warning("Higgsfield estimate unavailable for %s: %s", endpoint, e)
            return None
        try:
            return float(res["usd"])
        except (KeyError, TypeError, ValueError):
            # Some models (e.g. Kling 3.0) answer with a pricing description, not a number.
            log.debug("Higgsfield %s gave no numeric estimate; using the configured price", endpoint)
            return None

    def run_unflagged(self, endpoint: str, args: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        """`run`, but a result flagged nsfw is tried again (up to NSFW_TRIES in all) as a new request: the check
        runs on the generated output and often flags harmless pictures (an adult couple at a kitchen table). The
        first try keeps the key, so a request that already succeeded is reused, not paid again."""
        for attempt in range(NSFW_TRIES):
            try:
                return self.run(endpoint, args, idempotency_key if attempt == 0 else f"{idempotency_key}-r{attempt}")
            except ProviderError as e:
                if " nsfw" not in str(e) or attempt == NSFW_TRIES - 1:
                    raise
                log.warning("Higgsfield %s flagged the output as unsafe (try %s); trying again", endpoint, attempt + 1)
        raise AssertionError("unreachable")

    def run(self, endpoint: str, args: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        """Submit a request and poll until it finishes. Returns the completed status payload.

        The idempotency key includes a hash of the request: an identical resubmit is not charged twice, while a
        changed request (e.g. a retry with a fixed prompt) gets a new key instead of a 422."""
        body_hash = hashlib.sha1(json.dumps([endpoint, args], sort_keys=True, default=str).encode()).hexdigest()[:10]
        sub = self._post(endpoint, args, f"{idempotency_key}-{body_hash}")
        rid = sub.get("request_id")
        status_url = sub.get("status_url") or (f"/requests/{rid}/status" if rid else None)
        cancel_url = sub.get("cancel_url") or (f"/requests/{rid}/cancel" if rid else None)
        if not status_url:
            raise ProviderError(f"Higgsfield {endpoint}: no status_url in {sub}")
        deadline = time.monotonic() + self.cfg.timeout_s
        payload = sub
        while True:
            status = str(payload.get("status", "")).lower()
            if status == "completed":
                return payload
            if status in TERMINAL_FAIL:
                raise ProviderError(f"Higgsfield {endpoint} {status}: {payload.get('error') or ''}".strip())
            if time.monotonic() > deadline:
                canceled = bool(cancel_url) and self.cancel(cancel_url)
                note = "canceled" if canceled else "could not cancel; it may still finish and be charged"
                raise ProviderError(f"Higgsfield {endpoint} timed out after {self.cfg.timeout_s}s (request {rid}, {note})")
            time.sleep(self.cfg.poll_interval_s)
            payload = self._get(status_url)

    # ------------------------------------------------------------ provider

    def _image_args(self, req: SceneRequest, refs: list[str] | None = None) -> dict[str, Any]:
        args = {"prompt": req.image_prompt, **(req.image_args if req.image_endpoint else self.cfg.image_args)}
        return {**args, "image_urls": refs} if refs else args

    def reference_urls(self, paths: list[Path] | list[str]) -> list[str]:
        """Public URLs of the cast sheets, uploaded once and reused for a few hours."""
        urls = []
        for p in map(Path, paths):
            key = (str(p.resolve()), p.stat().st_mtime_ns)
            with _uploaded_lock:
                hit = _uploaded.get(key)
            if hit and time.time() - hit[1] < REF_TTL_S:
                urls.append(hit[0])
                continue
            url = self.upload(p)
            with _uploaded_lock:
                _uploaded[key] = (url, time.time())
            urls.append(url)
        return urls

    def _image_endpoint(self, req: SceneRequest) -> str:
        return req.image_endpoint or self.cfg.image_endpoint

    def _video_args(self, req: SceneRequest, image_url: str) -> dict[str, Any]:
        return {"prompt": req.motion_prompt, "image_url": image_url, "duration": req.duration_s, **self.cfg.video_args}

    def upload(self, path: Path) -> str:
        """Put a local picture on Higgsfield's storage; returns the public URL a model can read.
        Ask for a presigned URL, then PUT the bytes there with the headers it names and no API key."""
        content_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        res = self._post("files/generate-upload-url", {"content_type": content_type})
        upload_url, public_url = res.get("upload_url"), res.get("public_url")
        if not upload_url or not public_url:
            raise ProviderError(f"Higgsfield upload: no upload_url/public_url in {str(res)[:300]}")
        headers = res.get("upload_headers") or {"Content-Type": content_type}
        r = httpx.put(upload_url, content=path.read_bytes(), headers=headers, timeout=120)
        if r.status_code >= 400:
            raise ProviderError(f"Higgsfield upload -> {r.status_code}: {r.text[:300]}")
        return str(public_url)

    def estimate(self, req: SceneRequest) -> float:
        if req.image_path:
            vid = self._estimate(self.cfg.video_endpoint, self._video_args(req, "https://example.com/frame.jpg"))
            return vid if vid is not None else self.cfg.video_usd_per_second * req.duration_s
        fake_refs = ["https://example.com/sheet.png"] * len(req.reference_images)
        img = self._estimate(self._image_endpoint(req), self._image_args(req, fake_refs))
        vid = self._estimate(self.cfg.video_endpoint, self._video_args(req, "https://example.com/frame.jpg"))
        return (img if img is not None else self.cfg.image_usd) + (
            vid if vid is not None else self.cfg.video_usd_per_second * req.duration_s
        )

    def picture(self, prompt: str, out: Path, *, image_endpoint: str | None = None,
                image_args: dict[str, Any] | None = None, key: str = "",
                reference_images: list[Path] | None = None) -> tuple[Path, float]:
        endpoint = image_endpoint or self.cfg.image_endpoint
        args = {"prompt": prompt, **(image_args if image_endpoint and image_args else self.cfg.image_args)}
        if reference_images:
            args["image_urls"] = self.reference_urls(reference_images)
        usd = self._estimate(endpoint, args)
        res = self.run_unflagged(endpoint, args, f"{key or uuid.uuid4().hex}-pic")
        images = res.get("images") or []
        if not images or not images[0].get("url"):
            raise ProviderError(f"Higgsfield image returned no url: {res}")
        url = images[0]["url"]
        path = download(url, out.with_suffix("." + _ext(url, "png")))
        return path, usd if usd is not None else self.cfg.image_usd

    def generate(self, req: SceneRequest, out_dir: Path) -> SceneResult:
        key = req.key or uuid.uuid4().hex
        img: dict[str, Any] = {}
        if req.image_path:  # the user's own picture
            src = Path(req.image_path)
            out_dir.mkdir(parents=True, exist_ok=True)
            image_path = out_dir / f"scene_{req.index:02d}{src.suffix or '.jpg'}"
            if src.resolve() != image_path.resolve():
                shutil.copy(src, image_path)
            image_url = self.upload(src)
        else:
            refs = self.reference_urls(req.reference_images) if req.reference_images else None
            img = self.run_unflagged(self._image_endpoint(req), self._image_args(req, refs), f"{key}-img")
            images = img.get("images") or []
            if not images or not images[0].get("url"):
                raise ProviderError(f"Higgsfield image returned no url: {img}")
            image_url = images[0]["url"]
            image_path = download(image_url, out_dir / f"scene_{req.index:02d}.{_ext(image_url, 'png')}")

        vid = self.run_unflagged(self.cfg.video_endpoint, self._video_args(req, image_url), f"{key}-vid")
        video_url = (vid.get("video") or {}).get("url")
        if not video_url:
            raise ProviderError(f"Higgsfield video returned no url: {vid}")
        clip_path = download(video_url, out_dir / f"scene_{req.index:02d}.mp4")
        return SceneResult(
            req.index,
            str(image_path),
            str(clip_path),
            meta={"image_request": img.get("request_id"), "video_request": vid.get("request_id")},
        )


def _ext(url: str, default: str) -> str:
    tail = url.split("?")[0].rsplit(".", 1)
    return tail[1].lower() if len(tail) == 2 and len(tail[1]) <= 4 else default
