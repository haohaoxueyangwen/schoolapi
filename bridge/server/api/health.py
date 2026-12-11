from flask import Blueprint, jsonify, current_app

from genai_types import reset_chat_group_id, new_chat_group_id

health_bp = Blueprint('health', __name__)


@health_bp.route('/health', methods=['GET'])
def health_check():
    config = current_app.config["APP_CONFIG"]
    return jsonify({"status": "ok", "request_queue": config.upstream_lock.snapshot()}), 200


@health_bp.route('/context', methods=['GET'])
def context_status():
    config = current_app.config["APP_CONFIG"]
    threshold = int(min(config.context_window * .7, config.context_window - 8192 - 16384))
    return jsonify({"context_window": config.context_window, "context_window_source": "local_working_budget",
                    "school_hard_limit_verified": False, "recommended_compaction_tokens": threshold,
                    "recommended_compaction_ratio": .7, "recent_requests": dict(config.context_usage),
                    "request_queue": config.upstream_lock.snapshot()})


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
    return jsonify({"status": "ok", "chat_group_id": new_id}), 200
