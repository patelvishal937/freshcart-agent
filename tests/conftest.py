import threading

import pytest
import requests
from werkzeug.serving import make_server

from shop.app import app

PORT = 5097
SHOP = f"http://127.0.0.1:{PORT}"
PHONE = "9000000001"


@pytest.fixture(scope="session")
def shop_url():
    server = make_server("127.0.0.1", PORT, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SHOP
    server.shutdown()


@pytest.fixture
def fresh_shop(shop_url):
    """Resets the shop; tests may then set chaos. (Test code may use /mock/*; the agent never does.)"""
    requests.post(f"{shop_url}/mock/reset")
    return shop_url


def chaos(shop_url, **switches):
    requests.post(f"{shop_url}/mock/chaos", json=switches).raise_for_status()


def orders(shop_url):
    return requests.get(f"{shop_url}/mock/orders").json()
