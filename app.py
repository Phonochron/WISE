"""Entry point for the local server and WSGI deployment."""

from wise_ai.config import get_server_config
from wise_ai.web import create_app

app = create_app()


if __name__ == "__main__":
    app.run(**get_server_config())
