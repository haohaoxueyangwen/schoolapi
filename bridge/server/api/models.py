from flask import Blueprint, jsonify, g, current_app, request

from config import model_registry

models_bp = Blueprint('models', __name__)


@models_bp.route('/v1/models', methods=['GET'])
@models_bp.route('/models', methods=['GET'])
@models_bp.route('/translation/v1/models', methods=['GET'])
def list_models():
    token = g.get("token", "")
    config = current_app.config.get("APP_CONFIG")
    models_map = model_registry.get_models(token, _config=config)

    models = []
    for model_id, info in models_map.items():
        if request.path.startswith('/translation/') and model_id != 'deepseek-pro':
            continue
        models.append({
            "id": model_id,
            "name": info.name,
            "object": "model",
            "owned_by": info.root_ai_type,
            "max_tokens": info.max_tokens,
            "context_window": config.context_window,
            "context_window_source": "local_working_budget_not_verified_school_limit",
            "max_output_tokens": 8192,
            "usage_counting": "upstream_when_available_else_estimated",
            "description": info.description,
            "supports_thinking": info.supports_thinking,
            "thinking_default": info.supports_thinking and config.default_thinking and not request.path.startswith('/translation/'),
            "permission": []
        })
    return jsonify({"object": "list", "data": models, "stale": model_registry.stale,
                    "refreshed_at": model_registry._last_fetched or None})
