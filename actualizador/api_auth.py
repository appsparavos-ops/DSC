"""Small authentication helpers for machine-to-machine and admin API calls."""

import hmac


def extract_bearer_token(authorization_header):
    """Extract the token from a 'Bearer <token>' Authorization header, or return None."""
    if not isinstance(authorization_header, str):
        return None

    parts = authorization_header.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None

    token = parts[1].strip()
    return token or None


def is_valid_bearer_token(expected_token, authorization_header):
    """Return whether an Authorization header contains the expected bearer token."""
    if not isinstance(expected_token, str) or not expected_token.strip():
        return False

    token = extract_bearer_token(authorization_header)
    if token is None:
        return False

    return hmac.compare_digest(token, expected_token.strip())
