"""Donor-facing site. Only the health check exists so far."""

from fastapi import FastAPI

app = FastAPI(title="lavalink-pool")


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
