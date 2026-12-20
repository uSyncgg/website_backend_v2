import json
import uuid
from datetime import timedelta

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

from app.core import clock

KEY_ID = "test-key"
_login_key = ec.generate_private_key(ec.SECP256R1())


class LoginKeys(jwt.PyJWKClient):
    """
    Knows the test key instead of fetching Supabase's. Everything else about the check is real.
    """

    def __init__(self) -> None:
        super().__init__("https://supabase.invalid/jwks.json")

    def fetch_data(self):
        key = json.loads(ECAlgorithm.to_jwk(_login_key.public_key()))
        return {"keys": [key | {"kid": KEY_ID, "use": "sig", "alg": "ES256"}]}


def login_token(
    account_id: uuid.UUID, email: str, key: ec.EllipticCurvePrivateKey = _login_key
) -> str:
    return jwt.encode(
        {
            "sub": str(account_id),
            "email": email,
            "aud": "authenticated",
            "exp": clock.now() + timedelta(hours=1),
        },
        key,
        algorithm="ES256",
        headers={"kid": KEY_ID},
    )
