import logging

from flask import Flask, g, request

from config import Config, TokenExpiredError, LoginError
from auth.apikey import register_auth
from api import register_routes
from errors import openai_error


def create_app(config: Config) -> Flask:
    app = Flask(__name__)
    app.config["APP_CONFIG"] = config
    register_auth(app)

    @app.before_request
    def set_token():
        if request.path == "/health":
            return
        g.token = app.config["APP_CONFIG"].token_manager.get_token()

    @app.errorhandler(TokenExpiredError)
    def handle_token_expired(e):
        return openai_error(
            f"School login expired. Run main.py --relogin, then retry. Details: {e}",
            error_type="authentication_error",
            code="token_expired",
            status=503,
        )

    @app.errorhandler(LoginError)
    def handle_login_error(e):
        return openai_error(
            f"School login needs renewal. Run main.py --relogin, then retry. Details: {e}",
            error_type="authentication_error",
            code="login_failed",
            status=503,
        )

    register_routes(app)

    return app
