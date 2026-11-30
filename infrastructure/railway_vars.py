"""Upserts a variable on this Railway service, so a value that changes at
runtime (a rotated Spotify refresh token) survives the next restart."""
import logging
import os

import requests

log = logging.getLogger(__name__)

RAILWAY_API = "https://backboard.railway.com/graphql/v2"

_UPSERT_MUTATION = """
mutation variableUpsert($input: VariableUpsertInput!) {
    variableUpsert(input: $input)
}
"""

_REQUIRED_ENV = ("RAILWAY_API_TOKEN", "RAILWAY_PROJECT_ID", "RAILWAY_ENVIRONMENT_ID", "RAILWAY_SERVICE_ID")


def upsert_variable(session: requests.Session, name: str, value: str) -> bool:
    """True when Railway confirmed the upsert. Never logs the value or the
    response body: a GraphQL validation error can echo the input back."""
    env = {key: os.environ.get(key, "") for key in _REQUIRED_ENV}
    missing = [key for key, val in env.items() if not val]
    if missing:
        log.warning("railway upsert of %s skipped, missing env vars: %s", name, ", ".join(missing))
        return False

    try:
        resp = session.post(
            RAILWAY_API,
            json={
                "query": _UPSERT_MUTATION,
                "variables": {"input": {
                    "projectId": env["RAILWAY_PROJECT_ID"],
                    "environmentId": env["RAILWAY_ENVIRONMENT_ID"],
                    "serviceId": env["RAILWAY_SERVICE_ID"],
                    "name": name,
                    "value": value,
                    # A redeploy would restart the app mid-build for a value it already holds.
                    "skipDeploys": True,
                }},
            },
            headers={"Authorization": f"Bearer {env['RAILWAY_API_TOKEN']}"},
            timeout=10,
        )
    except requests.RequestException as e:
        log.warning("railway upsert of %s failed: %s", name, type(e).__name__)
        return False

    if not resp.ok:
        log.warning("railway upsert of %s failed: HTTP %s", name, resp.status_code)
        return False
    try:
        body = resp.json()
    except ValueError:
        log.warning("railway upsert of %s failed: response is not JSON", name)
        return False
    if body.get("errors") or not (body.get("data") or {}).get("variableUpsert"):
        log.warning("railway upsert of %s failed: GraphQL errors=%d", name, len(body.get("errors") or []))
        return False
    return True
