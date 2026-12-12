from flask import Blueprint, jsonify, current_app, request, g
from config import model_registry
from service import PROTOCOL, VERSION

from genai_types import reset_chat_group_id, new_chat_group_id

health_bp = Blueprint('health', __name__)


def _queue_status(config):
    chat = config.upstream_lock.snapshot()
    translation = config.translation_lock.snapshot()
    return {"busy": chat["busy"] or translation["busy"],
            "queued": chat["queued"] + translation["queued"]}


@health_bp.route('/health', methods=['GET'])
def health_check():
    config = current_app.config["APP_CONFIG"]
    return jsonify({"service": "SchoolAPI", "version": VERSION, "protocol": PROTOCOL, "status": "ok", "request_queue": _queue_status(config),
                    "queues": {"chat": config.upstream_lock.snapshot(), "translation": config.translation_lock.snapshot()}}), 200


@health_bp.get("/diagnostics")
def diagnostics():
    config = current_app.config["APP_CONFIG"]
    return jsonify(version=VERSION, **config.diagnostics.snapshot(),
                   catalog={"stale": model_registry.stale, "refreshed_at": model_registry._last_fetched or None},
                   cache=config.response_store.snapshot())


@health_bp.get("/ready")
def readiness():
    models = model_registry.get_models(g.token, _config=current_app.config["APP_CONFIG"])
    ok = bool(models) and not model_registry.stale
    return jsonify(service="SchoolAPI", version=VERSION, status="ready" if ok else "catalog_stale",
                   model_count=sum("image" not in key.lower() for key in models), refreshed_at=model_registry._last_fetched), 200 if ok else 503


@health_bp.route('/context', methods=['GET'])
def context_status():
    config = current_app.config["APP_CONFIG"]
    from provider.usage import compaction_policy
    with config.usage_guard:
        sessions = list(config.session_usage.values())
        recent = dict(config.context_usage)
    model = request.args.get("model") or (max(recent, key=lambda m: recent[m]["updated_at"]) if recent else "deepseek-pro")
    return jsonify({"context_window": config.context_window, "context_window_source": "local_working_budget",
                    "school_hard_limit_verified": False, "model": model, **compaction_policy(model, config.context_window),
                    "recent_requests": recent, "sessions": sessions, "request_queue": _queue_status(config)})


@health_bp.route('/translation/session', methods=['GET'])
def translation_session():
    return jsonify({"chat_group_id": new_chat_group_id("translation"), "persisted": True,
                    "model": "deepseek-pro", "thinking": False, "history": "current_excerpt_only"})


@health_bp.route('/reset', methods=['POST'])
@health_bp.route('/translation/reset', methods=['POST'])
def reset_dialog():
    """Reset the chatGroupId, starting a fresh dialog on the GenAI web UI.

    Useful when you want to start a new conversation without restarting
    the entire proxy server.
    """
    from flask import request
    new_id = reset_chat_group_id("translation" if request.path.startswith('/translation/') else "default")
    return jsonify({"service": "SchoolAPI", "version": VERSION, "protocol": PROTOCOL, "status": "ok", "chat_group_id": new_id}), 200
