from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    app: str
    version: str
    uptime_seconds: int
    env: str
    checks: dict[str, str]
