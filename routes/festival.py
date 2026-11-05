from flask import Blueprint, jsonify, request

import errors
from infrastructure.setlistfm_client import SetlistFMClient

_STATUS_BY_ERROR = {
    errors.FESTIVAL_URL_INVALID:     400,
    errors.FESTIVAL_NOT_FOUND:       404,
    errors.SETLISTFM_NOT_CONFIGURED: 503,
    errors.SETLISTFM_RATE_LIMITED:   429,
    errors.SETLISTFM_QUOTA_EXCEEDED: 429,
    errors.SETLISTFM_TIMEOUT:        504,
}


def create_festival_blueprint(setlistfm: SetlistFMClient, limiter) -> Blueprint:
    bp = Blueprint("festival", __name__)

    @bp.route("/api/festival-lineup")
    # Each import spends up to 11 calls of the site-wide daily setlist.fm quota.
    @limiter.limit("10/minute")
    def festival_lineup():
        lineup, err = setlistfm.get_festival_lineup(request.args.get("url", ""))
        if err:
            return jsonify({"error": err}), _STATUS_BY_ERROR.get(err, 502)
        return jsonify(lineup)

    return bp
