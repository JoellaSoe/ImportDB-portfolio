from unittest.mock import Mock, patch

from current_app.amazon_api import AmazonAPI


def _response(status_code, payload):
    response = Mock()
    response.status_code = status_code
    response.ok = 200 <= status_code < 300
    response.json.return_value = payload
    response.text = str(payload)
    response.headers = {}
    return response


def test_patch_refreshes_expired_token_and_returns_json():
    api = AmazonAPI(
        client_id="client",
        client_secret="secret",
        refresh_token="refresh",
        seller_id="seller",
    )
    api.access_token = "expired"
    unauthorized = _response(401, {"errors": []})
    accepted = _response(200, {"status": "ACCEPTED"})

    with patch(
        "current_app.amazon_api.requests.patch",
        side_effect=[unauthorized, accepted],
    ) as request_patch, patch.object(
        api,
        "get_access_token",
        return_value="renewed",
    ):
        result = api.patch(
            "listings/2021-08-01/items/seller/SKU",
            json_data={"productType": "TABLETOP_GAME", "patches": []},
            params={"marketplaceIds": ["A1PA6795UKMFR9"]},
        )

    assert result == {"status": "ACCEPTED"}
    assert api.access_token == "renewed"
    assert request_patch.call_count == 2
    assert request_patch.call_args.kwargs["headers"]["x-amz-access-token"] == "renewed"
